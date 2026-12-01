"""Tests for the write path: apply_plan() and its per-repository mutations."""

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from star_lists import (  # noqa: E402
    CREATE_LIST,
    SET_LISTS,
    Failure,
    apply_plan,
)


def stars(*names):
    return {name.lower(): {"node_id": name, "full_name": name} for name in names}


def remote(**members):
    return {name: {"id": name, "members": set(repos)} for name, repos in members.items()}


def lists(*entries):
    return [
        {"name": name, "description": None, "repos": repos} for name, repos in entries
    ]


def capture(func, *args, **kwargs):
    """Run apply_plan and return (exit_code, printed_output)."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = func(*args, **kwargs)
    return code, buffer.getvalue()


class ApplyPlanTest(unittest.TestCase):
    def test_up_to_date_does_nothing(self):
        with patch("star_lists.graphql") as gql, patch("star_lists.time.sleep"):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), remote(A=["x"]), False, True, True
            )
        self.assertEqual(code, 0)
        self.assertIn("Already up to date", out)
        gql.assert_not_called()

    def test_assigns_membership_with_one_mutation(self):
        with patch("star_lists.graphql", return_value={}) as gql, patch(
            "star_lists.time.sleep"
        ):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), remote(A=[]), False, True, True
            )
        self.assertEqual(code, 0)
        gql.assert_called_once_with(SET_LISTS, {"item": "x", "lists": ["A"]})
        self.assertIn("[1/1] x", out)
        self.assertIn("Done. 1 repositories updated.", out)

    def test_prune_sends_target_without_removed_list(self):
        with patch("star_lists.graphql", return_value={}) as gql, patch(
            "star_lists.time.sleep"
        ):
            code, _ = capture(
                apply_plan,
                lists(("A", ["x"]), ("B", [])),
                stars("x"),
                remote(A=[], B=["x"]),
                False,
                True,
                True,
            )
        self.assertEqual(code, 0)
        gql.assert_called_once_with(SET_LISTS, {"item": "x", "lists": ["A"]})

    def test_per_repository_failure_exits_one(self):
        with patch("star_lists.graphql", side_effect=Failure("boom")), patch(
            "star_lists.time.sleep"
        ):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), remote(A=[]), False, True, True
            )
        self.assertEqual(code, 1)
        self.assertIn("! x: boom", out)
        self.assertIn("Failed: 1", out)
        self.assertIn("Done. 0 repositories updated.", out)

    def test_missing_list_name_is_reported_without_mutating(self):
        plan = {
            "creates": [],
            "skipped_lists": [],
            "changes": [
                {"repo": "x", "target": {"Ghost"}, "add": ["Ghost"], "remove": []}
            ],
            "skipped": [],
            "excluded_private": [],
            "unassigned": [],
            "added": 1,
            "removed": 0,
        }
        with patch("star_lists.compute_changes", return_value=plan), patch(
            "star_lists.graphql"
        ) as gql, patch("star_lists.time.sleep"):
            code, out = capture(apply_plan, [], stars("x"), {}, False, True, True)
        self.assertEqual(code, 1)
        self.assertIn("list not available: Ghost", out)
        gql.assert_not_called()

    def test_creates_then_refetches_lists_before_assigning(self):
        calls = []

        def fake_graphql(query, variables=None, retries=5):
            calls.append((query, variables))
            if query == CREATE_LIST:
                return {"createUserList": {"list": {"name": "A", "id": "A"}}}
            return {}

        with patch("star_lists.graphql", side_effect=fake_graphql), patch(
            "star_lists.fetch_lists",
            return_value={"A": {"id": "A", "members": set()}},
        ) as refetch, patch("star_lists.time.sleep"):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), {}, False, True, True
            )
        self.assertEqual(code, 0)
        refetch.assert_called_once()
        self.assertEqual([query for query, _ in calls], [CREATE_LIST, SET_LISTS])
        self.assertEqual(calls[1][1], {"item": "x", "lists": ["A"]})
        self.assertIn("created list: A (public)", out)

    def test_failed_create_still_assigns_remaining_changes(self):
        def fake_graphql(query, variables=None, retries=5):
            if query == CREATE_LIST:
                raise Failure("name already taken")
            return {}

        with patch("star_lists.graphql", side_effect=fake_graphql), patch(
            "star_lists.fetch_lists", return_value={}
        ), patch("star_lists.time.sleep"):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), {}, False, True, True
            )
        self.assertIn("could not create A: name already taken", out)
        # A never exists, so the membership change must fail rather than guess an id.
        self.assertEqual(code, 1)
        self.assertIn("list not available: A", out)

    def test_aborts_without_confirmation(self):
        with patch("star_lists.graphql") as gql, patch(
            "builtins.input", return_value="n"
        ), patch("star_lists.time.sleep"):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), remote(A=[]), False, True, False
            )
        self.assertEqual(code, 1)
        self.assertIn("Aborted", out)
        gql.assert_not_called()

    def test_eof_without_yes_aborts_cleanly(self):
        with patch("star_lists.graphql") as gql, patch(
            "builtins.input", side_effect=EOFError
        ), patch("star_lists.time.sleep"):
            code, out = capture(
                apply_plan, lists(("A", ["x"])), stars("x"), remote(A=[]), False, True, False
            )
        self.assertEqual(code, 1)
        self.assertIn("No input available", out)
        gql.assert_not_called()


if __name__ == "__main__":
    unittest.main()
