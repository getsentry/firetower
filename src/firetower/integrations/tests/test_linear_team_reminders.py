from typing import Any
from unittest.mock import patch

import pytest
from pytest_django import Settings

from firetower.integrations.services.linear import LinearService


@pytest.fixture
def service(settings: Settings) -> LinearService:
    settings.LINEAR = {"API_KEY": "test"}
    return LinearService()


def page(
    issues: list[dict[str, Any]], has_next: bool = False, cursor: str | None = None
) -> dict[str, Any]:
    return {
        "issues": {
            "nodes": issues,
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
        }
    }


def test_filters_by_child_team_parent_team_number_and_existing_comments(
    service: LinearService,
):
    with patch.object(service, "_graphql", return_value=page([])) as graphql:
        assert service.get_misfiled_action_items("team-id", "reminder-marker") == []

    query, variables = graphql.call_args.args
    assert variables == {
        "filter": {
            "team": {"id": {"eq": "team-id"}},
            "number": {"gte": 2000},
            "parent": {"team": {"id": {"eq": "team-id"}}},
            "or": [
                {"comments": {"length": {"eq": 0}}},
                {"comments": {"every": {"body": {"notContains": "reminder-marker"}}}},
            ],
        },
        "after": None,
    }
    assert "includeArchived: true" in query
    assert "creator {" in query
    assert "displayName" in query


def test_paginates_all_candidates_before_posting(service: LinearService):
    first = {"id": "issue-1", "creator": None}
    second = {"id": "issue-2", "creator": {"id": "user-1", "displayName": "Name"}}
    with patch.object(
        service,
        "_graphql",
        side_effect=[page([first], True, "cursor-1"), page([second])],
    ) as graphql:
        assert service.get_misfiled_action_items("team-id", "marker") == [first, second]

    assert graphql.call_args_list[1].args[1]["after"] == "cursor-1"


@pytest.mark.parametrize("response", [None, {}, {"issues": None}])
def test_returns_none_when_query_fails(
    service: LinearService, response: dict[str, None] | None
):
    with patch.object(service, "_graphql", return_value=response):
        assert service.get_misfiled_action_items("team-id", "marker") is None


def test_does_not_return_partial_results_on_failure(service: LinearService):
    with patch.object(
        service,
        "_graphql",
        side_effect=[page([{"id": "issue-1"}], True, "cursor-1"), None],
    ):
        assert service.get_misfiled_action_items("team-id", "marker") is None


@pytest.mark.parametrize("cursor", [None, "cursor-1"])
def test_fails_closed_when_pagination_cannot_advance(
    service: LinearService, cursor: str | None, caplog: pytest.LogCaptureFixture
):
    with (
        patch.object(
            service,
            "_graphql",
            side_effect=[page([], True, "cursor-1"), page([], True, cursor)],
        ),
        caplog.at_level("INFO", logger="firetower.integrations.services.linear"),
    ):
        assert service.get_misfiled_action_items("team-id", "marker") is None

    assert "Incomplete Linear misfiled action item pagination" in caplog.text
    assert all(record.levelname == "INFO" for record in caplog.records)


def test_returns_fetched_batch_at_page_limit(service: LinearService):
    issues = [{"id": f"issue-{i}"} for i in range(1250)]
    with patch.object(
        service,
        "_graphql",
        side_effect=[
            page(issues[i * 50 : (i + 1) * 50], True, f"cursor-{i}") for i in range(25)
        ],
    ) as graphql:
        assert service.get_misfiled_action_items("team-id", "marker") == issues

    assert graphql.call_count == 25


def test_starts_a_fresh_sweep_on_next_call(service: LinearService):
    first_batch = [{"id": f"issue-{i}"} for i in range(25)]
    remaining = [{"id": "remaining-issue"}]
    with patch.object(
        service,
        "_graphql",
        side_effect=[
            *[
                page([issue], True, f"cursor-{i}")
                for i, issue in enumerate(first_batch)
            ],
            page(remaining),
        ],
    ) as graphql:
        assert service.get_misfiled_action_items("team-id", "marker") == first_batch
        assert service.get_misfiled_action_items("team-id", "marker") == remaining

    assert graphql.call_args_list[25].args[1]["after"] is None


@pytest.mark.parametrize("comment_id", [None, "stable-comment-id"])
def test_passes_optional_comment_id_without_retrying_mutation(
    service: LinearService, comment_id: str | None
):
    with patch.object(
        service, "_graphql", return_value={"commentCreate": {"success": True}}
    ) as graphql:
        assert service.create_comment("issue-1", "body", comment_id=comment_id)

    expected_input = {"issueId": "issue-1", "body": "body"}
    if comment_id is not None:
        expected_input["id"] = comment_id
    assert graphql.call_args.args[1] == {"input": expected_input}
    assert graphql.call_args.kwargs == {"retryable": False}
