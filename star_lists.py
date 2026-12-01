#!/usr/bin/env python3
"""star-lists — apply a YAML taxonomy to native GitHub star Lists."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - handled at runtime
    sys.exit(
        "Missing dependency: PyYAML\n"
        "Install with: pipx install pyyaml  (or: uv run --with pyyaml ...)"
    )

MUTATION_DELAY = 0.85  # GitHub allows ~80 content-generating requests per minute.

CREATE_LIST = """
mutation($name: String!, $description: String, $private: Boolean!) {
  createUserList(input: {name: $name, description: $description, isPrivate: $private}) {
    list { id name slug }
  }
}
"""

SET_LISTS = """
mutation($item: ID!, $lists: [ID!]!) {
  updateUserListsForItem(input: {itemId: $item, listIds: $lists}) {
    item { __typename }
  }
}
"""

LIST_ITEMS = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on UserList {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { ... on Repository { nameWithOwner } }
      }
    }
  }
}
"""

LISTS = """
query($cursor: String) {
  viewer {
    lists(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id name slug description isPrivate }
    }
  }
}
"""


class Failure(RuntimeError):
    pass


def run(cmd, stdin=None):
    try:
        proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    except FileNotFoundError:
        raise Failure("GitHub CLI not found. Install gh: https://cli.github.com")
    if proc.returncode != 0:
        raise Failure(proc.stderr.strip() or f"{cmd[0]} failed")
    return proc.stdout


def graphql(query, variables=None, retries=5):
    payload = json.dumps({"query": query, "variables": variables or {}})
    last = ""
    for attempt in range(retries):
        try:
            out = run(["gh", "api", "graphql", "--input", "-"], stdin=payload)
        except Failure as exc:
            last = str(exc)
            if "required scopes" in last or "NOT_FOUND" in last:
                break
            if any(
                token in last.lower()
                for token in (
                    "timeout",
                    "timed out",
                    "eof",
                    "temporarily",
                    "connection reset",
                    "connection refused",
                    "broken pipe",
                    "tls handshake",
                )
            ):
                time.sleep(10 * (attempt + 1))
                continue
            break
        data = json.loads(out)
        if data.get("errors"):
            message = json.dumps(data["errors"])
            if "secondary rate limit" in message.lower():
                time.sleep(30 * (attempt + 1))
                last = message
                continue
            raise Failure(message)
        return data["data"]
    hint = ""
    if "required scopes" in last:
        hint = (
            "\nThis command needs the `user` scope. Run:\n"
            "  gh auth refresh -h github.com -s user"
        )
    raise Failure(f"{last}{hint}")


def fetch_stars():
    out = run(["gh", "api", "user/starred", "--paginate", "--slurp"])
    pages = json.loads(out)
    repos = [repo for page in pages for repo in page]
    return {repo["full_name"].lower(): repo for repo in repos}


def fetch_lists():
    result = {}
    cursor = None
    while True:
        data = graphql(LISTS, {"cursor": cursor})
        block = data["viewer"]["lists"]
        for item in block["nodes"]:
            members = set()
            item_cursor = None
            while True:
                page = graphql(LIST_ITEMS, {"id": item["id"], "cursor": item_cursor})
                items = page["node"]["items"]
                members.update(node["nameWithOwner"] for node in items["nodes"])
                if not items["pageInfo"]["hasNextPage"]:
                    break
                item_cursor = items["pageInfo"]["endCursor"]
            result[item["name"]] = {
                "id": item["id"],
                "slug": item["slug"],
                "members": members,
            }
        if not block["pageInfo"]["hasNextPage"]:
            break
        cursor = block["pageInfo"]["endCursor"]
    return result


def load_config(path):
    if not path.exists():
        raise Failure(f"Config not found: {path}\nCopy categories.example.yml to {path} first.")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise Failure(f"Invalid YAML in {path}: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("lists"), list):
        raise Failure(f"{path} must contain a top-level `lists:` array.")
    return data["lists"]


def normalise(config):
    """Return list definitions with clean names and de-duplicated repo sets."""
    problems = []
    lists = []
    seen_names = set()
    for index, entry in enumerate(config, start=1):
        if not isinstance(entry, dict):
            problems.append(f"list #{index} is not a mapping")
            continue
        name = str(entry.get("name") or "").strip()
        description = str(entry.get("description") or "").strip() or None
        repos = entry.get("repos") or []
        if not name:
            problems.append(f"list #{index} has no name")
            continue
        if name in seen_names:
            problems.append(f"duplicate list name: {name}")
            continue
        seen_names.add(name)
        if not isinstance(repos, list) or not repos:
            problems.append(f"list '{name}' has no repos")
            continue
        clean = []
        seen = set()
        for repo in repos:
            repo = str(repo).strip()
            owner, _, repo_name = repo.partition("/")
            if repo.count("/") != 1 or not owner or not repo_name or " " in repo:
                problems.append(f"list '{name}': invalid repo '{repo}' (expected owner/name)")
                continue
            if repo.lower() in seen:
                problems.append(f"list '{name}': duplicate repo '{repo}'")
                continue
            seen.add(repo.lower())
            clean.append(repo)
        lists.append({"name": name, "description": description, "repos": clean})
    return lists, problems


def check_stars(lists, stars):
    problems = []
    configured = set()
    for item in lists:
        for repo in item["repos"]:
            key = repo.lower()
            if key not in stars:
                problems.append(f"not starred: {repo}")
            configured.add(key)
    unassigned = sorted(
        stars[key]["full_name"] for key in stars if key not in configured
    )
    return problems, configured, unassigned


def desired_membership(lists):
    desired = {}
    for item in lists:
        for repo in item["repos"]:
            desired.setdefault(repo.lower(), set()).add(item["name"])
    return desired


def build_plan(lists, stars, remote, prune):
    remote_by_name = remote
    managed = {item["name"] for item in lists}
    desired = desired_membership(lists)

    creates = [item for item in lists if item["name"] not in remote_by_name]

    current = {}
    for name, info in remote_by_name.items():
        for repo in info["members"]:
            current.setdefault(repo.lower(), set()).add(name)

    adds = []
    removes = []
    skipped = []
    removable_count = 0
    keys = set(desired) | set(current)
    for key in sorted(keys):
        want = desired.get(key, set())
        have = current.get(key, set())
        missing = want - have
        if missing:
            if key in stars:
                adds.append((key, sorted(missing)))
            else:
                skipped.append((key, sorted(missing)))
        removable = (have - want) & managed
        if removable:
            removable_count += len(removable)
            if prune:
                removes.append((key, sorted(removable)))

    return {
        "creates": creates,
        "adds": adds,
        "removes": removes,
        "skipped": skipped,
        "removable_count": removable_count,
        "managed": managed,
        "desired": desired,
        "current": current,
        "unassigned": [k for k in stars if k not in desired],
    }


def print_plan(plan, prune):
    print(f"Lists to create:   {len(plan['creates'])}")
    for item in plan["creates"]:
        print(f"  + {item['name']}")
    print(f"Memberships to add:    {len(plan['adds'])}")
    if prune:
        print(f"Memberships to remove: {len(plan['removes'])}")
    elif plan["removable_count"]:
        print(
            f"Memberships to remove: {plan['removable_count']}  "
            "(only with --prune)"
        )
    else:
        print("Memberships to remove: 0")
    if plan["skipped"]:
        print(f"Not starred, will skip: {len(plan['skipped'])}")
        for key, names in plan["skipped"]:
            print(f"  ! {key} -> {', '.join(names)}")
    if plan["unassigned"]:
        print(f"Starred but unassigned: {len(plan['unassigned'])}")
    for key, names in plan["adds"]:
        print(f"  + {key} -> {', '.join(names)}")
    for key, names in plan["removes"]:
        print(f"  - {key} <- {', '.join(names)}")


def apply_plan(plan, stars, remote, private, prune, assume_yes):
    total = len(plan["creates"]) + len(plan["adds"]) + len(plan["removes"])
    if total == 0:
        print("Already up to date.")
        return 0

    print_plan(plan, prune)
    if not assume_yes:
        try:
            answer = input(f"\nApply {total} changes? [y/N] ").strip().lower()
        except EOFError:
            print("\nNo input available. Use --yes to run non-interactively.")
            return 1
        if answer not in {"y", "yes"}:
            print("Aborted.")
            return 1

    for item in plan["creates"]:
        data = graphql(
            CREATE_LIST,
            {"name": item["name"], "description": item["description"], "private": private},
        )
        created = data["createUserList"]["list"]
        remote[created["name"]] = {
            "id": created["id"],
            "slug": created["slug"],
            "members": set(),
        }
        print(f"created list: {created['name']}")
        time.sleep(MUTATION_DELAY)

    def mutate(repo_key, list_names):
        repo = stars.get(repo_key)
        if repo is None:
            raise Failure("repository is no longer starred")
        missing = [name for name in list_names if name not in remote]
        if missing:
            raise Failure(f"list not available: {', '.join(missing)}")
        ids = {remote[name]["id"] for name in list_names}
        graphql(SET_LISTS, {"item": repo["node_id"], "lists": sorted(ids)})
        time.sleep(MUTATION_DELAY)

    done = 0
    failures = []
    for key, names in plan["adds"]:
        target = plan["current"].get(key, set()) | set(names)
        try:
            mutate(key, target)
        except Failure as exc:
            failures.append((key, str(exc)))
            print(f"  ! {key}: {exc}")
            continue
        done += 1
        print(f"  [{done}/{total}] + {key}")

    for key, names in plan["removes"]:
        target = plan["current"].get(key, set()) - set(names)
        try:
            mutate(key, target)
        except Failure as exc:
            failures.append((key, str(exc)))
            print(f"  ! {key}: {exc}")
            continue
        done += 1
        print(f"  [{done}/{total}] - {key}")

    print(f"\nDone. {done} repositories updated.")
    if failures:
        print(f"Failed: {len(failures)}. Re-run `apply` to retry them.")
        return 1
    return 0


def cmd_check(args):
    stars = fetch_stars()
    lists, problems = normalise(load_config(args.config))
    star_problems, configured, unassigned = check_stars(lists, stars)
    problems += star_problems
    print(f"Stars:       {len(stars)}")
    print(f"Configured:  {len(configured)} repos in {len(lists)} lists")
    print(f"Unassigned:  {len(unassigned)}")
    for repo in unassigned[:20]:
        print(f"  {stars[repo.lower()]['full_name']}")
    if len(unassigned) > 20:
        print(f"  ... and {len(unassigned) - 20} more")
    if problems:
        print(f"\nProblems ({len(problems)}):")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nConfig is valid.")
    return 0


def cmd_plan(args):
    stars = fetch_stars()
    lists, problems = normalise(load_config(args.config))
    if problems:
        for problem in problems:
            print(f"  - {problem}")
        return 1
    remote = fetch_lists()
    plan = build_plan(lists, stars, remote, args.prune)
    print_plan(plan, args.prune)
    return 0


def cmd_apply(args):
    stars = fetch_stars()
    lists, problems = normalise(load_config(args.config))
    if problems:
        print("Config has problems; run `check` first:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    remote = fetch_lists()
    plan = build_plan(lists, stars, remote, args.prune)
    return apply_plan(plan, stars, remote, args.private, args.prune, args.yes)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="star-lists",
        description="Apply a YAML taxonomy to native GitHub star Lists.",
    )
    parser.add_argument(
        "--config", type=Path, default=Path("categories.yml"), help="path to categories.yml"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="validate config against your stars")
    check.set_defaults(func=cmd_check)

    plan = sub.add_parser("plan", help="show what would change")
    plan.add_argument("--prune", action="store_true", help="also remove memberships")
    plan.set_defaults(func=cmd_plan)

    apply = sub.add_parser("apply", help="create lists and assign repositories")
    apply.add_argument("--prune", action="store_true", help="also remove memberships")
    apply.add_argument("--private", action="store_true", help="create private lists")
    apply.add_argument("--yes", action="store_true", help="skip confirmation")
    apply.set_defaults(func=cmd_apply)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Failure as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
