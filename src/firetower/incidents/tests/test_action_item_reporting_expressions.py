from django.db import connection
from django.db.models import Count, F, Q

from firetower.incidents.action_item_reporting import Median, _with_deadline
from firetower.incidents.models import ActionItem


def test_filtered_median_compiles_with_matching_parameters():
    query = ActionItem.objects.all().query
    expression = Median(F("priority"), filter=Q(status="Done")).resolve_expression(
        query
    )
    sql, params = query.get_compiler(connection=connection).compile(expression)
    assert "WITHIN GROUP (ORDER BY" in sql
    assert "FILTER (WHERE" in sql
    assert sql.count("%s") == len(params) == 1
    assert params == ("Done",)


def test_deadline_can_be_referenced_by_a_terminal_aggregate():
    query = _with_deadline(ActionItem.objects.all()).query
    expression = Count(F("reporting_deadline")).resolve_expression(
        query, summarize=True
    )
    sql, params = query.get_compiler(connection=connection).compile(expression)
    assert "reporting_deadline" in sql
    assert sql.count("%s") == len(params)
