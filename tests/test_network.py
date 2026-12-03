"""Tests for the network layer: run(), graphql(), fetch_stars(), fetch_lists().

These never touch the network or the `gh` binary; subprocess and gh calls are
replaced with fakes so retry, rate-limit and pagination behaviour is exercised.
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from star_lists import (  # noqa: E402
    LIST_ITEMS,
    LISTS,
    Failure,
    fetch_lists,
    fetch_stars,
    graphql,
    is_transient,
    run,
)


def completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["gh"], returncode, stdout=stdout, stderr=stderr)


def graphql_result(side_effect, retries=5):
    """Run graphql() with fakes and return (result_or_exception, run_mock, sleep_mock)."""
    with patch("star_lists.run", side_effect=side_effect) as run_mock:
        with patch("star_lists.time.sleep") as sleep_mock:
            try:
                result = graphql("query { viewer { login } }", {"id": "1"}, retries=retries)
            except Failure as exc:
                result = exc
    return result, run_mock, sleep_mock


class RunTest(unittest.TestCase):
    def test_returns_stdout(self):
        with patch("star_lists.subprocess.run", return_value=completed(stdout="ok\n")):
            self.assertEqual(run(["gh", "--version"]), "ok\n")

    def test_failure_message_is_redacted(self):
        token = "ghp_" + "a" * 30
        with patch("star_lists.subprocess.run", return_value=completed(1, stderr=f"bad {token}")):
            with self.assertRaises(Failure) as ctx:
                run(["gh", "api", "graphql"])
        self.assertNotIn(token, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_missing_gh_binary(self):
        with patch("star_lists.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(Failure) as ctx:
                run(["gh"])
        self.assertIn("GitHub CLI not found", str(ctx.exception))

    def test_timeout_mentions_limit(self):
        with patch(
            "star_lists.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 90)
        ):
            with self.assertRaises(Failure) as ctx:
                run(["gh", "api", "graphql"])
        self.assertIn("timed out after 90s", str(ctx.exception))

    def test_empty_stderr_falls_back_to_command_name(self):
        with patch("star_lists.subprocess.run", return_value=completed(1)):
            with self.assertRaises(Failure) as ctx:
                run(["gh", "api", "graphql"])
        self.assertEqual(str(ctx.exception), "gh failed")


class IsTransientTest(unittest.TestCase):
    def test_network_noise_is_transient(self):
        for message in ("connection reset", "HTTP 429", "TLS handshake timeout"):
            self.assertTrue(is_transient(message), message)

    def test_scope_errors_are_not_transient(self):
        self.assertFalse(is_transient("INSUFFICIENT_SCOPES"))


class GraphqlTest(unittest.TestCase):
    def test_returns_data(self):
        result, _, _ = graphql_result(['{"data": {"viewer": {"login": "me"}}}'])
        self.assertEqual(result, {"viewer": {"login": "me"}})

    def test_sends_query_and_variables_as_json(self):
        _, run_mock, _ = graphql_result(['{"data": {}}'])
        payload = json.loads(run_mock.call_args.kwargs["stdin"])
        self.assertEqual(payload["query"], "query { viewer { login } }")
        self.assertEqual(payload["variables"], {"id": "1"})

    def test_retries_transient_failure_then_succeeds(self):
        result, run_mock, sleep_mock = graphql_result(
            [Failure("connection reset by peer"), '{"data": {"ok": true}}']
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(run_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)

    def test_permanent_failure_is_not_retried(self):
        result, run_mock, sleep_mock = graphql_result([Failure("Could not resolve host")])
        self.assertIsInstance(result, Failure)
        self.assertEqual(run_mock.call_count, 1)
        sleep_mock.assert_not_called()

    def test_secondary_rate_limit_backs_off_and_retries(self):
        result, run_mock, sleep_mock = graphql_result(
            [
                '{"errors": [{"message": "You have exceeded a secondary rate limit"}]}',
                '{"data": {"ok": true}}',
            ]
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(run_mock.call_count, 2)
        sleep_mock.assert_called_once_with(30)

    def test_other_graphql_errors_raise_immediately(self):
        result, run_mock, _ = graphql_result(
            ['{"errors": [{"message": "Field does not exist"}]}']
        )
        self.assertIsInstance(result, Failure)
        self.assertIn("Field does not exist", str(result))
        self.assertEqual(run_mock.call_count, 1)

    def test_graphql_error_message_is_redacted(self):
        token = "github_pat_" + "b" * 30
        result, _, _ = graphql_result(
            ['{"errors": [{"message": "bad token %s"}]}' % token]
        )
        self.assertIsInstance(result, Failure)
        self.assertNotIn(token, str(result))

    def test_exhausts_retries_with_backoff_and_no_final_sleep(self):
        result, run_mock, sleep_mock = graphql_result([Failure("timed out")] * 10, retries=3)
        self.assertIsInstance(result, Failure)
        self.assertEqual(run_mock.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [10, 20])

    def test_secondary_rate_limit_backoff_escalates(self):
        result, _, sleep_mock = graphql_result(
            ['{"errors": [{"message": "secondary rate limit"}]}'] * 3, retries=3
        )
        self.assertIsInstance(result, Failure)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [30, 60])

    def test_response_without_data_is_a_failure(self):
        for payload in ('{"errors": []}', '{"data": null}', '{"other": 1}'):
            result, _, _ = graphql_result([payload])
            self.assertIsInstance(result, Failure, payload)
            self.assertIn("unexpected response", str(result), payload)

    def test_invalid_json_is_reported(self):
        result, _, _ = graphql_result(["not json at all"])
        self.assertIsInstance(result, Failure)
        self.assertIn("unexpected response", str(result))

    def test_missing_scope_adds_refresh_hint(self):
        result, _, _ = graphql_result([Failure("INSUFFICIENT_SCOPES: needs user scope")])
        self.assertIsInstance(result, Failure)
        self.assertIn("gh auth refresh", str(result))


class FetchStarsTest(unittest.TestCase):
    def test_parses_newline_delimited_pages_and_lowercases_keys(self):
        out = (
            '{"full_name": "Owner/Repo", "node_id": "1"}\n'
            "\n"
            '{"full_name": "a/b", "node_id": "2", "private": true}\n'
        )
        with patch("star_lists.run", return_value=out) as run_mock:
            repos = fetch_stars()
        self.assertEqual(set(repos), {"owner/repo", "a/b"})
        self.assertEqual(repos["owner/repo"]["node_id"], "1")
        self.assertTrue(repos["a/b"]["private"])
        self.assertIn("--paginate", run_mock.call_args.args[0])

    def test_retries_once_after_timeout(self):
        with patch(
            "star_lists.run",
            side_effect=[Failure("command timed out after 300s"), '{"full_name": "a/b"}'],
        ) as run_mock:
            repos = fetch_stars()
        self.assertEqual(list(repos), ["a/b"])
        self.assertEqual(run_mock.call_count, 2)

    def test_unexpected_payload_is_a_failure(self):
        with patch("star_lists.run", return_value="<html>nope</html>"):
            with self.assertRaises(Failure) as ctx:
                fetch_stars()
        self.assertIn("unexpected star payload", str(ctx.exception))

    def test_non_timeout_failure_is_not_retried(self):
        with patch(
            "star_lists.run", side_effect=Failure("HTTP 401: Bad credentials")
        ) as run_mock:
            with self.assertRaises(Failure):
                fetch_stars()
        self.assertEqual(run_mock.call_count, 1)


class FetchListsTest(unittest.TestCase):
    def fake(self, list_pages, item_pages, calls=None):
        def fake_graphql(query, variables=None, retries=5):
            if calls is not None:
                calls.append((query, variables))
            cursor = (variables or {}).get("cursor")
            if query == LISTS:
                index = 0 if cursor is None else int(cursor)
                nodes = []
                for entry in list_pages[index]:
                    pages = item_pages[entry["id"]]
                    nodes.append(
                        {
                            "id": entry["id"],
                            "name": entry["name"],
                            "items": {
                                "pageInfo": {
                                    "hasNextPage": len(pages) > 1,
                                    "endCursor": "1" if len(pages) > 1 else None,
                                },
                                "nodes": pages[0],
                            },
                        }
                    )
                return {
                    "viewer": {
                        "lists": {
                            "pageInfo": {
                                "hasNextPage": index + 1 < len(list_pages),
                                "endCursor": str(index + 1),
                            },
                            "nodes": nodes,
                        }
                    }
                }
            if query == LIST_ITEMS:
                pages = item_pages[variables["id"]]
                index = 0 if cursor is None else int(cursor)
                page = pages[index]
                return {
                    "node": {
                        "items": {
                            "pageInfo": {
                                "hasNextPage": index + 1 < len(pages),
                                "endCursor": str(index + 1),
                            },
                            "nodes": page,
                        }
                    }
                }
            raise AssertionError(f"unexpected query: {query!r}")

        return fake_graphql

    def test_nested_items_need_no_follow_up_query(self):
        calls = []
        fake = self.fake(
            list_pages=[[{"id": "L1", "name": "Tools"}]],
            item_pages={"L1": [[{"nameWithOwner": "a/b"}, {}, {"nameWithOwner": "c/d"}]]},
            calls=calls,
        )
        with patch("star_lists.graphql", side_effect=fake):
            lists = fetch_lists()
        self.assertEqual(lists["Tools"]["members"], {"a/b", "c/d"})
        self.assertEqual([query for query, _ in calls], [LISTS])

    def test_paginates_list_pages_and_falls_back_for_large_lists(self):
        fake = self.fake(
            list_pages=[[{"id": "L1", "name": "Tools"}], [{"id": "L2", "name": "Web"}]],
            item_pages={
                "L1": [[{"nameWithOwner": "a/b"}], [{"nameWithOwner": "c/d"}, {}]],
                "L2": [[{"nameWithOwner": "e/f"}]],
            },
        )
        with patch("star_lists.graphql", side_effect=fake):
            lists = fetch_lists()
        self.assertEqual(lists["Tools"]["id"], "L1")
        self.assertEqual(lists["Tools"]["members"], {"a/b", "c/d"})
        self.assertEqual(lists["Web"]["members"], {"e/f"})

    def test_follow_up_query_reuses_the_nested_cursor(self):
        calls = []
        fake = self.fake(
            list_pages=[[{"id": "L1", "name": "Tools"}]],
            item_pages={"L1": [[{"nameWithOwner": "a/b"}], [{"nameWithOwner": "c/d"}]]},
            calls=calls,
        )
        with patch("star_lists.graphql", side_effect=fake):
            fetch_lists()
        follow_up = [variables for query, variables in calls if query == LIST_ITEMS]
        self.assertEqual(follow_up, [{"id": "L1", "cursor": "1"}])

    def test_duplicate_list_name_is_a_failure(self):
        fake = self.fake(
            list_pages=[[{"id": "L1", "name": "Tools"}, {"id": "L2", "name": "Tools"}]],
            item_pages={"L1": [[]], "L2": [[]]},
        )
        with patch("star_lists.graphql", side_effect=fake):
            with self.assertRaises(Failure) as ctx:
                fetch_lists()
        self.assertIn("duplicate list name", str(ctx.exception))

    def test_list_that_vanishes_mid_read_is_a_failure(self):
        def fake_graphql(query, variables=None, retries=5):
            if query == LISTS:
                return {
                    "viewer": {
                        "lists": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "id": "L1",
                                    "name": "Tools",
                                    "items": {
                                        "pageInfo": {
                                            "hasNextPage": True,
                                            "endCursor": "1",
                                        },
                                        "nodes": [{"nameWithOwner": "a/b"}],
                                    },
                                }
                            ],
                        }
                    }
                }
            return {"node": None}

        with patch("star_lists.graphql", side_effect=fake_graphql):
            with self.assertRaises(Failure) as ctx:
                fetch_lists()
        self.assertIn("list disappeared", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
