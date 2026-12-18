import json
import logging
import re
import time
from datetime import timedelta
from typing import Any

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from firetower.integrations.models import LinearOAuthToken
from firetower.json_values import optional_str

logger = logging.getLogger(__name__)

LINEAR_API_URL = "https://api.linear.app/graphql"
LINEAR_TOKEN_URL = "https://api.linear.app/oauth/token"

LINEAR_STATE_TYPE_MAP = {
    "triage": "Todo",
    "backlog": "Todo",
    "unstarted": "Todo",
    "started": "In Progress",
    "completed": "Done",
    "canceled": "Canceled",
    "duplicate": "Canceled",
}

TOKEN_LIFETIME = timedelta(days=30)
TOKEN_REFRESH_BUFFER = timedelta(days=1)

# Transient failures (timeouts, gateway errors) from Linear are retried with
# exponential backoff before giving up, so brief upstream blips don't surface
# as errors.
LINEAR_RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
LINEAR_DEFAULT_MAX_RETRIES = 3
LINEAR_DEFAULT_RETRY_BACKOFF_SECONDS = 1.0
LINEAR_DEFAULT_TIMEOUT_SECONDS = 30

ISSUE_FIELDS = """
    id
    identifier
    title
    url
    priority
    createdAt
    updatedAt
    completedAt
    dueDate
    slaBreachesAt
    team {
        id
        key
        name
    }
    labels {
        nodes {
            id
        }
    }
    state {
        id
        type
    }
    assignee {
        id
        email
    }
"""

CHILD_ISSUE_PAGE_FIELDS = f"""
    nodes {{
        {ISSUE_FIELDS}
    }}
    pageInfo {{
        hasNextPage
        endCursor
    }}
"""


class LinearError(Exception):
    """Raised when a Linear API call fails outright.

    A "failure" means the call could not be completed successfully: a transport
    error, a non-OK HTTP response, a GraphQL ``errors`` payload, or a missing /
    invalid access token. It is distinct from a call that *succeeds* but returns
    an empty or absent result (e.g. an issue that genuinely does not exist),
    which callers observe as ``None``.
    """


# Exact message Linear returns when an ``issue(id:)`` lookup references an
# issue that does not exist. Matched case-insensitively. Deliberately specific
# to a missing *issue* (not a generic "not found") so unrelated errors
# (team/user/project not found, auth, etc.) still surface as failures rather
# than being mistaken for an empty issue lookup.
_ISSUE_NOT_FOUND_MESSAGE = "could not find referenced issue"


_MAX_LOGGED_ERRORS_LEN = 2000


def _summarize_graphql_errors(errors: Any) -> str:
    """Render a GraphQL ``errors`` payload as a compact string for logging.

    The log formatter drops ``extra={}``, so the raw payload is folded into the
    message itself to make the actual Linear error visible in Cloud Run logs.
    Falls back to ``repr`` for anything not JSON-serializable and truncates so a
    huge payload can't blow up a log line.
    """
    try:
        rendered = json.dumps(errors, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        rendered = repr(errors)
    if len(rendered) > _MAX_LOGGED_ERRORS_LEN:
        rendered = rendered[:_MAX_LOGGED_ERRORS_LEN] + "…[truncated]"
    return rendered


def _error_is_not_found(err: Any) -> bool:
    """True iff a single GraphQL error is Linear's issue-not-found error.

    Linear responds to an ``issue(id:)`` lookup for a nonexistent identifier
    with a "Could not find referenced Issue." error rather than a null result.
    That sentinel text has been observed in two places depending on the Linear
    API version: the top-level ``message`` (older) and, more recently, only in
    ``extensions.userPresentableMessage`` (with ``message`` reduced to the terse
    "Entity not found: Issue"). Check both so a genuinely-absent issue is not
    misclassified as "Linear unreachable" and sent to degraded mode.
    """
    if not isinstance(err, dict):
        return False
    extensions = err.get("extensions")
    user_message = (
        extensions.get("userPresentableMessage", "")
        if isinstance(extensions, dict)
        else ""
    )
    haystack = f"{err.get('message', '')} {user_message}".lower()
    return _ISSUE_NOT_FOUND_MESSAGE in haystack


def _errors_are_not_found(errors: Any) -> bool:
    """True iff every GraphQL error in ``errors`` is an issue-not-found error.

    We only treat the response as an empty (not-found) result when *all* returned
    errors are that specific issue-not-found error, so a response mixing a real
    failure with a not-found error still raises.
    """
    if not isinstance(errors, list) or not errors:
        return False
    return all(_error_is_not_found(err) for err in errors)


def _complete_connection_data(
    response: dict[str, Any], field: str
) -> dict[str, Any] | None:
    """Keep sibling nodes only when every GraphQL error names a specific node."""
    data = response.get("data")
    connection = data.get(field) if isinstance(data, dict) else None
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    errors = response.get("errors")
    if not isinstance(nodes, list) or not isinstance(errors, list) or not errors:
        return None

    failed_indices = set()
    for error in errors:
        path = error.get("path") if isinstance(error, dict) else None
        if not isinstance(path, list) or len(path) < 3 or path[:2] != [field, "nodes"]:
            return None
        index = path[2]
        if type(index) is not int or not 0 <= index < len(nodes):
            return None
        failed_indices.add(index)

    return {
        field: {
            "nodes": [node for i, node in enumerate(nodes) if i not in failed_indices]
        }
    }


def parse_project_number(identifier: str) -> int | None:
    """Return the integer N when ``identifier`` is exactly
    ``f"{settings.PROJECT_KEY}-<digits>"`` (e.g. ``"INC-2353"`` -> ``2353``),
    otherwise ``None`` (e.g. ``"PRODENG-1404"`` or ``"INC-abc"``).
    """
    match = re.fullmatch(rf"{re.escape(settings.PROJECT_KEY)}-(\d+)", identifier)
    if match is None:
        return None
    return int(match.group(1))


class LinearService:
    def __init__(
        self, *, timeout: int | None = None, max_retries: int | None = None
    ) -> None:
        assert settings.LINEAR is not None
        self.client_id = settings.LINEAR.get("CLIENT_ID")
        self.client_secret = settings.LINEAR.get("CLIENT_SECRET")
        self.api_key = optional_str(settings.LINEAR.get("API_KEY"))
        configured_max_retries = (
            max_retries
            if max_retries is not None
            else settings.LINEAR.get("MAX_RETRIES", LINEAR_DEFAULT_MAX_RETRIES)
        )
        self.max_retries: int = max(1, configured_max_retries)
        self.retry_backoff_seconds: float = settings.LINEAR.get(
            "RETRY_BACKOFF_SECONDS", LINEAR_DEFAULT_RETRY_BACKOFF_SECONDS
        )
        self.timeout: int = (
            timeout if timeout is not None else LINEAR_DEFAULT_TIMEOUT_SECONDS
        )
        self._workflow_states_cache: dict[str, str] | None = None

    @classmethod
    def for_allocation(cls) -> "LinearService":
        """Construct a service with the tight timeout/retry budget used by the
        incident allocation path.

        The allocator calls Linear while holding a DB lock, so it uses a bounded
        timeout and fewer retries than the default budget to ensure a hung or
        slow Linear can't hold the lock for the full default duration.
        """
        return cls(
            timeout=settings.INCIDENT_ALLOC_LINEAR_TIMEOUT,
            max_retries=settings.INCIDENT_ALLOC_LINEAR_RETRIES,
        )

    def _request_new_token(self) -> str | None:
        try:
            response = requests.post(
                LINEAR_TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "scope": "read,write",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
            access_token = data["access_token"]
            if not isinstance(access_token, str):
                raise ValueError("Linear token response has a non-string access_token")

            expires_in = data.get("expires_in")
            if expires_in is not None:
                expires_at = timezone.now() + timedelta(seconds=expires_in)
            else:
                expires_at = timezone.now() + TOKEN_LIFETIME

            LinearOAuthToken.objects.all().delete()
            LinearOAuthToken.objects.create(
                access_token=access_token,
                expires_at=expires_at,
            )

            logger.info("Obtained new Linear OAuth token")
            return access_token
        except requests.RequestException:
            logger.exception("Failed to obtain Linear OAuth token")
            return None
        except (KeyError, ValueError):
            logger.exception("Unexpected response from Linear token endpoint")
            return None

    def _get_access_token(self) -> str | None:
        if self.api_key:
            return self.api_key

        if not self.client_id or not self.client_secret:
            return None

        token = LinearOAuthToken.get_singleton()
        if token and token.expires_at > timezone.now() + TOKEN_REFRESH_BUFFER:
            return token.access_token

        return self._request_new_token()

    def _make_graphql_request(
        self, query: str, variables: dict[str, Any] | None, access_token: str
    ) -> requests.Response:
        auth_value = access_token if self.api_key else f"Bearer {access_token}"
        return requests.post(
            LINEAR_API_URL,
            json={"query": query, "variables": variables or {}},
            headers={
                "Authorization": auth_value,
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
        )

    def _raise_if_requested(self, message: str, *, raise_on_error: bool) -> None:
        """Raise ``LinearError`` when the caller opted in, otherwise do nothing.

        Lets a failed Linear call fall back to the historical ``None`` return
        while allowing opt-in callers to distinguish a failure from a genuine
        empty result.
        """
        if raise_on_error:
            raise LinearError(message)

    def _graphql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        retryable: bool = True,
        *,
        raise_on_error: bool = False,
        not_found_is_empty: bool = False,
        partial_connection: str | None = None,
    ) -> dict[str, Any] | None:
        access_token = self._get_access_token()
        if not access_token:
            logger.warning(
                "Cannot make Linear API call - no valid access token available"
            )
            self._raise_if_requested(
                "No valid Linear access token available",
                raise_on_error=raise_on_error,
            )
            return None

        max_attempts = self.max_retries if retryable else 1
        for attempt in range(max_attempts):
            is_last_attempt = attempt == max_attempts - 1
            try:
                assert access_token is not None
                response = self._make_graphql_request(query, variables, access_token)

                if response.status_code == 401:
                    if self.api_key:
                        logger.error(
                            "Linear API returned 401 with api_key — key is invalid or expired"
                        )
                        self._raise_if_requested(
                            "Linear API returned 401 — api_key is invalid or expired",
                            raise_on_error=raise_on_error,
                        )
                        return None

                    logger.info("Linear token expired, requesting new token")
                    access_token = self._request_new_token()
                    if not access_token:
                        self._raise_if_requested(
                            "Linear token refresh failed after 401",
                            raise_on_error=raise_on_error,
                        )
                        return None

                    response = self._make_graphql_request(
                        query, variables, access_token
                    )

                if (
                    response.status_code in LINEAR_RETRYABLE_STATUS_CODES
                    and not is_last_attempt
                ):
                    self._sleep_before_retry(attempt)
                    continue

                if not response.ok:
                    logger.error(
                        "Linear API returned %d: %s",
                        response.status_code,
                        response.text,
                    )
                    self._raise_if_requested(
                        f"Linear API returned HTTP {response.status_code}",
                        raise_on_error=raise_on_error,
                    )
                    return None

                try:
                    data = response.json()
                except ValueError:
                    # A 2xx response whose body is not valid JSON is a broken
                    # response, not a transient transport error, so don't retry.
                    # Surface it as a failure (LinearError for raise_on_error
                    # callers) rather than letting the ValueError propagate and
                    # crash callers like the allocator, which only expect
                    # LinearError for Linear failures.
                    logger.exception("Linear API returned non-JSON response")
                    self._raise_if_requested(
                        "Linear API returned a non-JSON response",
                        raise_on_error=raise_on_error,
                    )
                    return None

                if "errors" in data:
                    # Looking up an issue by an identifier that does not exist
                    # (e.g. the placeholder slot the allocator wants to mint)
                    # comes back as a GraphQL "entity not found" error rather
                    # than a null result. When the caller asked for it, treat
                    # that specific case as a genuine empty result (None) so a
                    # missing issue is not mistaken for "Linear unreachable".
                    if not_found_is_empty and _errors_are_not_found(data["errors"]):
                        return None
                    logger.error(
                        "Linear GraphQL errors: %s",
                        _summarize_graphql_errors(data["errors"]),
                        extra={"errors": data["errors"]},
                    )
                    if partial_connection is not None:
                        partial = _complete_connection_data(data, partial_connection)
                        if partial is not None:
                            return partial
                    self._raise_if_requested(
                        "Linear GraphQL response contained errors",
                        raise_on_error=raise_on_error,
                    )
                    return None

                result = data.get("data")
                if result is None:
                    # A 200 OK carrying a null/absent top-level "data" with no
                    # "errors" key is an anomalous/failed response, not a genuine
                    # empty result. Treat it as a failure so raise_on_error
                    # callers don't mistake it for "not found". Default callers
                    # still get None (unchanged behavior).
                    logger.error("Linear API returned no top-level data")
                    self._raise_if_requested(
                        "Linear API returned no data",
                        raise_on_error=raise_on_error,
                    )
                    return None
                return result
            except requests.RequestException:
                if not is_last_attempt:
                    self._sleep_before_retry(attempt)
                    continue
                logger.exception("Linear API request failed")
                self._raise_if_requested(
                    "Linear API request failed", raise_on_error=raise_on_error
                )
                return None

        self._raise_if_requested(
            "Linear API call failed", raise_on_error=raise_on_error
        )
        return None

    def _sleep_before_retry(self, attempt: int) -> None:
        time.sleep(self.retry_backoff_seconds * (2**attempt))

    def _parse_issue(
        self, issue: dict[str, Any], relation_type: str = "child"
    ) -> dict[str, Any]:
        state_type = (issue.get("state") or {}).get("type", "")
        status = LINEAR_STATE_TYPE_MAP.get(state_type, "Todo")
        assignee = issue.get("assignee") or {}
        team = issue.get("team") or {}
        created_at = issue.get("createdAt")
        updated_at = issue.get("updatedAt")
        completed_at = issue.get("completedAt")
        due_date = issue.get("dueDate")
        sla_breaches_at = issue.get("slaBreachesAt")
        return {
            "id": issue["id"],
            "identifier": issue["identifier"],
            "title": issue["title"],
            "url": issue["url"],
            "status": status,
            "priority": issue.get("priority", 0),
            "label_ids": [
                label["id"] for label in (issue.get("labels") or {}).get("nodes", [])
            ],
            "created_at": parse_datetime(created_at) if created_at else None,
            "linear_updated_at": parse_datetime(updated_at) if updated_at else None,
            "completed_at": parse_datetime(completed_at) if completed_at else None,
            "due_date": parse_date(due_date) if due_date else None,
            "sla_breaches_at": (
                parse_datetime(sla_breaches_at) if sla_breaches_at else None
            ),
            "linear_team_id": team.get("id") or "",
            "linear_team_key": team.get("key") or "",
            "linear_team_name": team.get("name") or "",
            "assignee_email": assignee.get("email"),
            "assignee_linear_id": assignee.get("id"),
            "relation_type": relation_type,
        }

    def get_issue(
        self, issue_id: str, *, raise_on_error: bool = False
    ) -> dict[str, Any] | None:
        """Fetch a Linear issue by id.

        By default (``raise_on_error=False``) any failure -- including the call
        failing outright -- is reported as ``None``, matching historical
        behavior. When ``raise_on_error=True``, ``None`` is returned *only* when
        the call succeeded and the issue is genuinely absent; a failed call
        raises :class:`LinearError` so callers can distinguish "not found" from
        "could not tell".
        """
        query = f"""
        query($id: String!) {{
            issue(id: $id) {{
                {ISSUE_FIELDS}
            }}
        }}
        """
        data = self._graphql(
            query,
            {"id": issue_id},
            raise_on_error=raise_on_error,
            not_found_is_empty=True,
        )
        if not data or not data.get("issue"):
            return None
        issue = data["issue"]
        return {
            "id": issue["id"],
            "identifier": issue["identifier"],
            "title": issue["title"],
            "url": issue["url"],
            "state_id": (issue.get("state") or {}).get("id", ""),
            "state_type": (issue.get("state") or {}).get("type", ""),
        }

    def get_user_by_email(self, email: str) -> dict[str, str] | None:
        query = """
        query($email: String!) {
            users(filter: { email: { eq: $email } }) {
                nodes {
                    id
                    email
                }
            }
        }
        """
        data = self._graphql(query, {"email": email})
        if not data:
            return None
        nodes = data.get("users", {}).get("nodes", [])
        if not nodes:
            return None
        return {"id": nodes[0]["id"], "email": nodes[0]["email"]}

    def create_issue(
        self,
        title: str,
        description: str,
        team_id: str,
        project_id: str | None = None,
        state_id: str | None = None,
        assignee_id: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any] | None:
        mutation = """
        mutation($input: IssueCreateInput!) {
            issueCreate(input: $input) {
                success
                issue {
                    id
                    identifier
                    url
                }
            }
        }
        """
        input_data: dict[str, Any] = {
            "title": title,
            "description": description,
            "teamId": team_id,
        }
        if project_id:
            input_data["projectId"] = project_id
        if state_id:
            input_data["stateId"] = state_id
        if assignee_id:
            input_data["assigneeId"] = assignee_id
        if priority is not None:
            input_data["priority"] = priority

        data = self._graphql(mutation, {"input": input_data}, retryable=False)
        if not data:
            return None

        result = data.get("issueCreate", {})
        if not result.get("success"):
            logger.error("Linear issueCreate failed", extra={"result": result})
            return None

        issue = result.get("issue")
        if not issue:
            logger.error("Linear issueCreate returned no issue")
            return None

        return {
            "id": issue["id"],
            "identifier": issue["identifier"],
            "url": issue["url"],
        }

    def add_issue_label(self, issue_id: str, label_id: str) -> bool:
        """Add a label atomically without replacing any existing issue labels."""
        mutation = """
        mutation($id: String!, $labelId: String!) {
            issueAddLabel(id: $id, labelId: $labelId) {
                success
            }
        }
        """
        data = self._graphql(mutation, {"id": issue_id, "labelId": label_id})
        if not data:
            return False
        return data.get("issueAddLabel", {}).get("success") is True

    def create_attachment(self, issue_id: str, url: str, title: str) -> bool:
        mutation = """
        mutation($input: AttachmentCreateInput!) {
            attachmentCreate(input: $input) {
                success
            }
        }
        """
        data = self._graphql(
            mutation,
            {"input": {"issueId": issue_id, "url": url, "title": title}},
            retryable=False,
        )
        if not data:
            return False

        return data.get("attachmentCreate", {}).get("success") is True

    def get_misfiled_action_items(
        self, team_id: str, reminder_marker: str
    ) -> list[dict[str, Any]] | None:
        """Find unnotified child issues in the incident team, in any status."""
        query = """
        query($filter: IssueFilter!, $after: String) {
            issues(
                filter: $filter, includeArchived: true, first: 50, after: $after
            ) {
                nodes {
                    id
                    identifier
                    creator {
                        id
                        displayName
                    }
                }
                pageInfo {
                    hasNextPage
                    endCursor
                }
            }
        }
        """
        issue_filter = {
            "team": {"id": {"eq": team_id}},
            "number": {"gte": 2000},
            "parent": {"team": {"id": {"eq": team_id}}},
            "or": [
                {"comments": {"length": {"eq": 0}}},
                {"comments": {"every": {"body": {"notContains": reminder_marker}}}},
            ],
        }
        issues: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(25):
            data = self._graphql(query, {"filter": issue_filter, "after": cursor})
            if not data or not data.get("issues"):
                return None
            page = data["issues"]
            issues.extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]:
                return issues
            next_cursor = optional_str(page["pageInfo"]["endCursor"])
            if not next_cursor or next_cursor == cursor:
                logger.info("Incomplete Linear misfiled action item pagination")
                return None
            cursor = next_cursor

        logger.info(
            "Reached Linear misfiled action item page limit; returning %d issues "
            "and leaving the rest for the next run",
            len(issues),
        )
        return issues

    def create_comment(
        self, issue_id: str, body: str, *, comment_id: str | None = None
    ) -> bool:
        mutation = """
        mutation($input: CommentCreateInput!) {
            commentCreate(input: $input) {
                success
            }
        }
        """
        input_data = {"issueId": issue_id, "body": body}
        if comment_id is not None:
            input_data["id"] = comment_id
        data = self._graphql(mutation, {"input": input_data}, retryable=False)
        if not data:
            return False

        return data.get("commentCreate", {}).get("success") is True

    def update_issue(
        self,
        issue_id: str,
        title: str | None = None,
        description: str | None = None,
        state_id: str | None = None,
        assignee_id: str | None = None,
        priority: int | None = None,
        sla_started_at: str | None = None,
        sla_breaches_at: str | None = None,
        sla_type: str | None = None,
    ) -> bool:
        mutation = """
        mutation($id: String!, $input: IssueUpdateInput!) {
            issueUpdate(id: $id, input: $input) {
                success
            }
        }
        """
        input_data: dict[str, Any] = {}
        if title is not None:
            input_data["title"] = title
        if description is not None:
            input_data["description"] = description
        if state_id is not None:
            input_data["stateId"] = state_id
        if assignee_id is not None:
            input_data["assigneeId"] = assignee_id
        if priority is not None:
            input_data["priority"] = priority
        if sla_started_at is not None:
            input_data["slaStartedAt"] = sla_started_at
        if sla_breaches_at is not None:
            input_data["slaBreachesAt"] = sla_breaches_at
        if sla_type is not None:
            input_data["slaType"] = sla_type

        if not input_data:
            return True

        data = self._graphql(
            mutation, {"id": issue_id, "input": input_data}, retryable=False
        )
        if not data:
            return False

        return data.get("issueUpdate", {}).get("success") is True

    def get_workflow_states(self, team_id: str) -> dict[str, str] | None:
        if self._workflow_states_cache is not None:
            return self._workflow_states_cache

        query = """
        query($teamId: String!) {
            team(id: $teamId) {
                states {
                    nodes {
                        id
                        name
                        type
                    }
                }
            }
        }
        """
        data = self._graphql(query, {"teamId": team_id})
        if not data:
            return None

        team = data.get("team")
        if not team:
            return None

        states: dict[str, str] = {}
        for node in team.get("states", {}).get("nodes", []):
            state_type = node.get("type", "")
            if state_type not in states:
                states[state_type] = node["id"]

            state_name = node.get("name", "").lower().replace(" ", "_")
            if state_name and state_name not in states:
                states[state_name] = node["id"]

        self._workflow_states_cache = states
        return states

    def _parse_child_issue_page(
        self, issue: dict[str, Any] | None
    ) -> tuple[list[dict[str, Any]], str | None] | None:
        children = (issue or {}).get("children") or {}
        nodes = children.get("nodes")
        page_info = children.get("pageInfo") or {}
        has_next_page = page_info.get("hasNextPage")
        if not isinstance(nodes, list) or not isinstance(has_next_page, bool):
            return None
        cursor = page_info.get("endCursor") if has_next_page else None
        if has_next_page and not cursor:
            return None
        return [self._parse_issue(node, "child") for node in nodes], cursor

    def get_child_issues(self, issue_id: str) -> list[dict[str, Any]] | None:
        query = f"""
        query($issueId: String!, $after: String) {{
            issue(id: $issueId) {{
                children(first: 50, after: $after) {{
                    {CHILD_ISSUE_PAGE_FIELDS}
                }}
            }}
        }}
        """

        issues: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(25):
            variables: dict[str, Any] = {"issueId": issue_id}
            if cursor is not None:
                variables["after"] = cursor

            data = self._graphql(query, variables)
            page = self._parse_child_issue_page((data or {}).get("issue"))
            if page is None:
                return None
            nodes, next_cursor = page
            issues.extend(nodes)
            if next_cursor is None:
                return issues
            if next_cursor == cursor:
                return None
            cursor = next_cursor

        return None

    def get_child_issues_batch(
        self, issue_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch child lists for a small batch, omitting missing or incomplete parents."""
        issue_ids = list(dict.fromkeys(issue_ids))
        if not issue_ids:
            return {}

        query = f"""
        query($issueIds: [ID!]!, $count: Int!) {{
            issues(first: $count, includeArchived: true, filter: {{id: {{in: $issueIds}}}}) {{
                nodes {{
                    id
                    identifier
                    children(first: 5) {{
                        {CHILD_ISSUE_PAGE_FIELDS}
                    }}
                }}
            }}
        }}
        """
        data = self._graphql(
            query,
            {"issueIds": issue_ids, "count": len(issue_ids)},
            partial_connection="issues",
        )
        parents = ((data or {}).get("issues") or {}).get("nodes") or []
        requested = set(issue_ids)
        complete = {}
        for parent in parents:
            keys = requested.intersection((parent["id"], parent["identifier"]))
            page = self._parse_child_issue_page(parent)
            if not keys or page is None:
                continue
            nodes, cursor = page
            children = self.get_child_issues(parent["id"]) if cursor else nodes
            if children is not None:
                complete.update(dict.fromkeys(keys, children))
        return complete
