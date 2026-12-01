import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from star_lists import (
    ConfigFailure,
    Failure,
    compute_changes,
    load_config,
    normalise,
    redact,
)


def stars(*names):
    return {name.lower(): {"node_id": name, "full_name": name} for name in names}


def remote(**members):
    return {name: {"id": name, "members": set(repos)} for name, repos in members.items()}


def lists(*entries):
    return [
        {"name": name, "description": None, "repos": repos} for name, repos in entries
    ]


class ComputeChangesTest(unittest.TestCase):
    def test_up_to_date(self):
        plan = compute_changes(
            lists(("A", ["x"])), stars("x"), remote(A=["x"]), prune=True
        )
        self.assertEqual(plan["changes"], [])

    def test_add_one_membership(self):
        plan = compute_changes(lists(("A", ["x"])), stars("x"), remote(A=[]), prune=False)
        self.assertEqual(len(plan["changes"]), 1)
        change = plan["changes"][0]
        self.assertEqual(change["target"], {"A"})
        self.assertEqual(change["add"], ["A"])

    def test_move_between_managed_lists_is_one_mutation(self):
        plan = compute_changes(
            lists(("A", ["x"]), ("B", [])),
            stars("x"),
            remote(A=[], B=["x"]),
            prune=True,
        )
        self.assertEqual(len(plan["changes"]), 1)
        change = plan["changes"][0]
        self.assertEqual(change["target"], {"A"})
        self.assertEqual(change["add"], ["A"])
        self.assertEqual(change["remove"], ["B"])

    def test_without_prune_keeps_old_membership(self):
        plan = compute_changes(
            lists(("A", ["x"]), ("B", [])),
            stars("x"),
            remote(A=[], B=["x"]),
            prune=False,
        )
        change = plan["changes"][0]
        self.assertEqual(change["target"], {"A", "B"})
        self.assertEqual(change["remove"], [])

    def test_prune_preserves_unmanaged_lists(self):
        plan = compute_changes(
            lists(("A", ["x"])), stars("x"), remote(A=[], Other=["x"]), prune=True
        )
        change = plan["changes"][0]
        self.assertEqual(change["target"], {"A", "Other"})
        self.assertEqual(change["remove"], [])

    def test_prune_to_empty_target(self):
        plan = compute_changes(
            lists(("A", []), ("B", [])), stars("x"), remote(A=["x"]), prune=True
        )
        change = plan["changes"][0]
        self.assertEqual(change["target"], set())
        self.assertEqual(change["remove"], ["A"])

    def test_multiple_lists_per_repo(self):
        plan = compute_changes(
            lists(("A", ["x"]), ("B", ["x"])), stars("x"), remote(A=["x"], B=[]), prune=False
        )
        change = plan["changes"][0]
        self.assertEqual(change["target"], {"A", "B"})
        self.assertEqual(change["add"], ["B"])

    def test_unstarred_repo_is_skipped(self):
        plan = compute_changes(lists(("A", ["x"])), stars(), remote(A=[]), prune=True)
        self.assertEqual(plan["changes"], [])
        self.assertEqual(plan["skipped"], [("x", ["A"])])

    def test_each_repo_appears_once(self):
        plan = compute_changes(
            lists(("A", ["x", "y"]), ("B", ["x"])),
            stars("x", "y"),
            remote(A=["x"], B=["y"]),
            prune=True,
        )
        repos = [change["repo"] for change in plan["changes"]]
        self.assertEqual(len(repos), len(set(repos)))

    def test_public_only_excludes_private(self):
        star = stars("x")
        star["x"]["private"] = True
        plan = compute_changes(
            lists(("A", ["x"])), star, remote(A=[]), prune=False, public_only=True
        )
        self.assertEqual(plan["changes"], [])
        self.assertEqual(plan["excluded_private"], [("x", ["A"])])

    def test_public_only_prunes_private_from_managed_list(self):
        star = stars("x")
        star["x"]["private"] = True
        plan = compute_changes(
            lists(("A", ["x"])), star, remote(A=["x"]), prune=True, public_only=True
        )
        self.assertEqual(plan["excluded_private"], [("x", ["A"])])
        self.assertEqual(plan["changes"][0]["target"], set())
        self.assertEqual(plan["changes"][0]["remove"], ["A"])

    def test_public_only_without_prune_keeps_existing_membership(self):
        star = stars("x")
        star["x"]["private"] = True
        plan = compute_changes(
            lists(("A", ["x"])), star, remote(A=["x"]), prune=False, public_only=True
        )
        self.assertEqual(plan["changes"], [])
        self.assertEqual(plan["removed"], 0)

    def test_public_only_skips_list_with_only_private_repos(self):
        star = stars("x")
        star["x"]["private"] = True
        plan = compute_changes(
            lists(("Secret", ["x"])), star, remote(), prune=False, public_only=True
        )
        self.assertEqual(plan["creates"], [])
        self.assertEqual(plan["skipped_lists"], ["Secret"])

    def test_public_only_does_not_count_excluded_as_unassigned(self):
        star = stars("x")
        star["x"]["private"] = True
        plan = compute_changes(
            lists(("A", ["x"])), star, remote(A=[]), prune=False, public_only=True
        )
        self.assertEqual(plan["unassigned"], [])

    def test_excluded_private_uses_canonical_name(self):
        star = {"owner/x": {"node_id": "1", "full_name": "Owner/X", "private": True}}
        plan = compute_changes(
            lists(("A", ["owner/x"])), star, remote(A=[]), prune=False, public_only=True
        )
        self.assertEqual(plan["excluded_private"], [("Owner/X", ["A"])])

    def test_remote_case_collision_is_config_failure(self):
        with self.assertRaises(ConfigFailure):
            compute_changes(lists(("ai", ["x"])), stars("x"), remote(AI=[]), prune=True)


class NormaliseTest(unittest.TestCase):
    def test_rejects_case_insensitive_duplicate_names(self):
        entries, problems = normalise(
            [{"name": "AI", "repos": ["x"]}, {"name": "ai", "repos": ["y"]}]
        )
        self.assertEqual(len(entries), 1)
        self.assertTrue(any("case-insensitive" in problem for problem in problems))

    def test_rejects_bad_repo_strings(self):
        _, problems = normalise(
            [{"name": "A", "repos": ["/x", "x/", "a/b/c", "ok/repo"]}]
        )
        self.assertEqual(len(problems), 3)

    def test_removes_duplicate_repo_in_same_list(self):
        entries, problems = normalise(
            [{"name": "A", "repos": ["x/y", "X/Y"]}]
        )
        self.assertEqual(entries[0]["repos"], ["x/y"])
        self.assertTrue(any("duplicate repo" in problem for problem in problems))


class RedactTest(unittest.TestCase):
    def test_hides_authorization_header(self):
        out = redact("Authorization: Bearer abc.def.ghi")
        self.assertNotIn("abc.def.ghi", out)
        self.assertIn("[REDACTED]", out)

    def test_hides_github_tokens(self):
        token = "ghp_" + "a" * 30
        self.assertNotIn(token, redact(f"error {token}"))

    def test_keeps_ordinary_text(self):
        self.assertEqual(redact("required scopes: user"), "required scopes: user")


class LoadConfigTest(unittest.TestCase):
    def test_rejects_oversized_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as fh:
            fh.write("lists: []\n")
            fh.write("#" * 1_000_001)
            path = Path(fh.name)
        try:
            with self.assertRaises(Failure):
                load_config(path)
        finally:
            path.unlink()


if __name__ == "__main__":
    unittest.main()
