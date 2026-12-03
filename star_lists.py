#!/usr/bin/env python3
"""star-lists — apply a YAML taxonomy to native GitHub star Lists."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - handled at runtime
    sys.exit(
        "Missing dependency: PyYAML\n"
        "Install with: python3 -m pip install pyyaml"
    )

MUTATION_DELAY = 0.85  # GitHub allows ~80 content-generating requests per minute.
GH_TIMEOUT = 90

CREATE_LIST = """
mutation($name: String!, $description: String, $private: Boolean!) {
  createUserList(input: {name: $name, description: $description, isPrivate: $private}) {
    list { id name }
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
      nodes {
        id
        name
        items(first: 100) {
          pageInfo { hasNextPage endCursor }
          nodes { ... on Repository { nameWithOwner } }
        }
      }
    }
  }
}
"""


class Failure(RuntimeError):
    pass


class ConfigFailure(Failure):
    pass


def redact(text):
    """Strip credential-shaped strings before echoing third-party output."""
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)authorization:[^\n]*", "Authorization: [REDACTED]", text)
    text = re.sub(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", "[REDACTED]", text)
    text = re.sub(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b", "[REDACTED]", text)
    return text


def run(cmd, stdin=None, timeout=GH_TIMEOUT):
    try:
        proc = subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError:
        raise Failure("GitHub CLI not found. Install gh: https://cli.github.com")
    except subprocess.TimeoutExpired:
        raise Failure(f"command timed out after {timeout}s: {' '.join(cmd[:3])}")
    if proc.returncode != 0:
        raise Failure(redact(proc.stderr.strip()) or f"{cmd[0]} failed")
    return proc.stdout


def is_transient(message):
    message = message.lower()
    return any(
        token in message
        for token in (
            "timeout",
            "timed out",
            "eof",
            "temporarily",
            "connection reset",
            "connection refused",
            "broken pipe",
            "tls handshake",
            "rate limit",
            "http 429",
            "too many requests",
        )
    )


def graphql(query, variables=None, retries=5):
    payload = json.dumps({"query": query, "variables": variables or {}})
    last = ""
    for attempt in range(retries):
        try:
            out = run(["gh", "api", "graphql", "--input", "-"], stdin=payload)
        except Failure as exc:
            last = str(exc)
            if is_transient(last):
                if attempt + 1 < retries:
                    time.sleep(10 * (attempt + 1))
                continue
            break
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise Failure(redact(f"unexpected response from gh: {out[:200]}"))
        if data.get("errors"):
            message = json.dumps(data["errors"])
            if "rate limit" in message.lower():
                if attempt + 1 < retries:
                    time.sleep(30 * (attempt + 1))
                last = message
                continue
            raise Failure(redact(message))
        if data.get("data") is None:
            raise Failure(redact(f"unexpected response from gh: {out[:200]}"))
        return data["data"]
    if any(token in last.upper() for token in ("INSUFFICIENT_SCOPES", "REQUIRED SCOPES")):
        last += (
            "\nThis command needs the `user` scope. Run:\n"
            "  gh auth refresh -h github.com -s user"
        )
    raise Failure(last or "graphql request failed")


def fetch_stars():
    cmd = ["gh", "api", "user/starred?per_page=100", "--paginate", "-q", ".[]"]
    try:
        out = run(cmd, timeout=300)
    except Failure as exc:
        if "timed out" not in str(exc).lower():
            raise
        out = run(cmd, timeout=300)
    repos = {}
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            repo = json.loads(line)
        except json.JSONDecodeError:
            raise Failure(f"unexpected star payload: {line[:120]}")
        repos[repo["full_name"].lower()] = repo
    return repos


def fetch_lists():
    result = {}
    cursor = None
    while True:
        data = graphql(LISTS, {"cursor": cursor})
        block = data["viewer"]["lists"]
        for item in block["nodes"]:
            members = set()
            items = item["items"]
            members.update(
                entry["nameWithOwner"]
                for entry in items["nodes"]
                if entry.get("nameWithOwner")
            )
            item_cursor = items["pageInfo"]["endCursor"]
            # Only lists with more than 100 items need the follow-up query.
            while items["pageInfo"]["hasNextPage"]:
                page = graphql(LIST_ITEMS, {"id": item["id"], "cursor": item_cursor})
                node = page.get("node")
                if not node:
                    raise Failure(f"list disappeared while reading it: {item['name']}")
                items = node["items"]
                members.update(
                    entry["nameWithOwner"]
                    for entry in items["nodes"]
                    if entry.get("nameWithOwner")
                )
                item_cursor = items["pageInfo"]["endCursor"]
            if item["name"] in result:
                raise Failure(f"duplicate list name on GitHub: {item['name']}")
            result[item["name"]] = {"id": item["id"], "members": members}
        if not block["pageInfo"]["hasNextPage"]:
            break
        cursor = block["pageInfo"]["endCursor"]
    return result


def load_config(path):
    if not path.exists() and path == Path("categories.yml") and Path("categories.yaml").exists():
        path = Path("categories.yaml")
    if not path.exists():
        raise Failure(f"Config not found: {path}\nCopy categories.example.yml to {path} first.")
    if path.stat().st_size > 1_000_000:
        raise Failure(f"Config is larger than 1 MB; refusing to parse {path}.")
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
        if name.lower() in seen_names:
            problems.append(f"duplicate list name (case-insensitive): {name}")
            continue
        seen_names.add(name.lower())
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
    private = sorted(
        stars[key]["full_name"]
        for key in configured
        if key in stars and stars[key].get("private")
    )
    return problems, configured, unassigned, private


def desired_membership(lists):
    desired = {}
    for item in lists:
        for repo in item["repos"]:
            desired.setdefault(repo.lower(), set()).add(item["name"])
    return desired


def check_remote_names(lists, remote):
    """Fail loudly when config names collide with existing lists by case only."""
    by_lower = {}
    for name in remote:
        by_lower.setdefault(name.lower(), []).append(name)
    for names in by_lower.values():
        if len(names) > 1:
            raise Failure(
                "duplicate list names differing only by case: " + ", ".join(sorted(names))
            )
    for item in lists:
        matches = by_lower.get(item["name"].lower(), [])
        if matches and item["name"] not in matches:
            raise ConfigFailure(
                f"list '{item['name']}' already exists as '{matches[0]}'; "
                "use the exact name or rename the list on GitHub"
            )


def compute_changes(lists, stars, remote, prune, public_only=False):
    """Build the full desired state per repository.

    With --prune, memberships in lists defined by the config are removed.
    Memberships in lists the config does not define are always preserved.
    With public_only, private repositories are left out of the desired state.
    """
    check_remote_names(lists, remote)
    managed = {item["name"] for item in lists}
    desired = desired_membership(lists)
    all_desired = set(desired)

    excluded_private = []
    if public_only:
        for key in sorted(desired):
            if stars.get(key, {}).get("private"):
                excluded_private.append(
                    (stars[key]["full_name"], sorted(desired.pop(key)))
                )

    current = {}
    for name, info in remote.items():
        for repo in info["members"]:
            current.setdefault(repo.lower(), set()).add(name)

    changes = []
    skipped = []
    for key in sorted(set(desired) | set(current)):
        want = desired.get(key, set())
        have = current.get(key, set())
        if key not in stars:
            if want or have:
                skipped.append((key, sorted(want | have)))
            continue
        if not want and not have:
            continue
        target = want | (have - managed if prune else have)
        if target != have:
            changes.append(
                {
                    "repo": key,
                    "target": target,
                    "add": sorted(target - have),
                    "remove": sorted(have - target),
                }
            )

    creates = []
    skipped_lists = []
    for item in lists:
        if item["name"] in remote:
            continue
        if public_only and not any(repo.lower() in desired for repo in item["repos"]):
            skipped_lists.append(item["name"])
        else:
            creates.append(item)

    return {
        "creates": creates,
        "skipped_lists": skipped_lists,
        "changes": changes,
        "skipped": skipped,
        "excluded_private": excluded_private,
        "unassigned": [key for key in stars if key not in all_desired],
        "added": sum(len(change["add"]) for change in changes),
        "removed": sum(len(change["remove"]) for change in changes),
    }


def print_plan(plan, prune):
    width = 30
    print(f"{'Lists to create:':<{width}}{len(plan['creates'])}")
    for item in plan["creates"]:
        print(f"  + {item['name']}")
    print(f"{'Repositories to update:':<{width}}{len(plan['changes'])}")
    print(f"{'Memberships:':<{width}}+{plan['added']} / -{plan['removed']}"
          + ("" if prune else "  (removals need --prune)"))
    if plan["skipped"]:
        print(f"{'Not starred, skipping:':<{width}}{len(plan['skipped'])}")
        for key, names in plan["skipped"]:
            print(f"  ! {key} -> {', '.join(names)}")
    if plan["skipped_lists"]:
        print(f"{'Lists skipped (private only):':<{width}}{len(plan['skipped_lists'])}")
        for name in plan["skipped_lists"]:
            print(f"  ! {name}")
    if plan["excluded_private"]:
        print(f"{'Private, excluded:':<{width}}{len(plan['excluded_private'])}")
        for name, lists in plan["excluded_private"]:
            print(f"  ! {name} -> {', '.join(lists)}")
    if plan["unassigned"]:
        print(f"{'Starred but unassigned:':<{width}}{len(plan['unassigned'])}")
    if plan["changes"]:
        print()
        for change in plan["changes"]:
            parts = []
            if change["add"]:
                parts.append("+" + ", ".join(change["add"]))
            if change["remove"]:
                parts.append("-" + ", ".join(change["remove"]))
            print(f"  {change['repo']}  {'  '.join(parts)}")


def create_lists(items, private, failures):
    """Create lists and return the (name, id) pairs the API handed back."""
    created = []
    for item in items:
        try:
            data = graphql(
                CREATE_LIST,
                {
                    "name": item["name"],
                    "description": item["description"],
                    "private": private,
                },
            )
            result = data["createUserList"]["list"]
            created.append((result["name"], result["id"]))
            print(f"created list: {result['name']} ({'private' if private else 'public'})")
        except Failure as exc:
            failures.append((item["name"], str(exc)))
            print(f"  ! could not create {item['name']}: {exc}")
        time.sleep(MUTATION_DELAY)
    return created


def apply_plan(lists, stars, remote, private, prune, assume_yes, public_only=False):
    plan = compute_changes(lists, stars, remote, prune, public_only)
    total = len(plan["creates"]) + len(plan["changes"])
    if total == 0:
        if plan["skipped"] or plan["skipped_lists"] or plan["excluded_private"]:
            print_plan(plan, prune)
        else:
            print("Already up to date.")
        return 0

    print_plan(plan, prune)
    if not assume_yes:
        parts = []
        if plan["creates"]:
            visibility = "private" if private else "public"
            parts.append(f"create {plural(len(plan['creates']), visibility + ' list')}")
        if plan["changes"]:
            parts.append(f"update {plural(len(plan['changes']), 'repository')}")
        try:
            answer = input(f"\n{' and '.join(parts)}? [y/N] ").strip().lower()
        except EOFError:
            print("\nNo input available. Use --yes to run non-interactively.")
            return 1
        if answer not in {"y", "yes"}:
            print("Aborted.")
            return 1

    failures = []
    if plan["creates"]:
        created = create_lists(plan["creates"], private, failures)
        # A freshly created list is empty, so no re-read is needed: merge it in
        # and recompute. GitHub Lists has no per-repository membership query.
        for name, list_id in created:
            remote[name] = {"id": list_id, "members": set()}
        plan = compute_changes(lists, stars, remote, prune, public_only)
        if plan["changes"]:
            print(f"\nApplying {len(plan['changes'])} repository updates.")

    done = 0
    for change in plan["changes"]:
        key = change["repo"]
        repo = stars.get(key)
        if repo is None:
            message = "repository is no longer starred"
            failures.append((key, message))
            print(f"  ! {key}: {message}")
            continue
        missing = [name for name in change["target"] if name not in remote]
        if missing:
            message = f"list not available: {', '.join(missing)}"
            failures.append((key, message))
            print(f"  ! {key}: {message}")
            continue
        ids = sorted(remote[name]["id"] for name in change["target"])
        try:
            graphql(SET_LISTS, {"item": repo["node_id"], "lists": ids})
        except Failure as exc:
            failures.append((key, str(exc)))
            print(f"  ! {key}: {exc}")
            continue
        done += 1
        print(f"  [{done}/{len(plan['changes'])}] {key}")
        time.sleep(MUTATION_DELAY)

    print(f"\nDone. {done} repositories updated.")
    if failures:
        print(f"Failed: {len(failures)}. Re-run `apply` to retry them.")
        return 1
    return 0


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def cmd_check(args):
    stars = fetch_stars()
    lists, problems = normalise(load_config(args.config))
    star_problems, configured, unassigned, private = check_stars(lists, stars)
    problems += star_problems
    print(f"Stars:       {len(stars)}")
    print(f"Configured:  {plural(len(configured), 'repo')} in {plural(len(lists), 'list')}")
    print(f"Unassigned:  {len(unassigned)}")
    for repo in unassigned[:20]:
        print(f"  {stars[repo.lower()]['full_name']}")
    if len(unassigned) > 20:
        print(f"  ... and {len(unassigned) - 20} more")
    if private:
        print(f"Private:     {len(private)} in config (names live in your YAML; do not commit it)")
        for repo in private[:10]:
            print(f"  {repo}")
        if len(private) > 10:
            print(f"  ... and {len(private) - 10} more")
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
    print_plan(compute_changes(lists, stars, remote, args.prune, args.public_only), args.prune)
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
    return apply_plan(
        lists, stars, remote, args.private, args.prune, args.yes, args.public_only
    )


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="path to categories.yml (default: ./categories.yml)",
    )

    parser = argparse.ArgumentParser(
        prog="star-lists",
        description="Apply a YAML taxonomy to native GitHub star Lists.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("categories.yml"),
        help="path to categories.yml (default: ./categories.yml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", parents=[common], help="validate config against your stars")
    check.set_defaults(func=cmd_check)

    plan = sub.add_parser("plan", parents=[common], help="show what would change")
    plan.add_argument("--prune", action="store_true", help="also remove memberships")
    plan.add_argument("--public-only", action="store_true", help="skip private repositories (with --prune, also remove them from lists in this file)")
    plan.set_defaults(func=cmd_plan)

    apply = sub.add_parser("apply", parents=[common], help="create lists and assign repositories")
    apply.add_argument("--prune", action="store_true", help="also remove memberships")
    apply.add_argument("--private", action="store_true", help="create private lists")
    apply.add_argument("--public-only", action="store_true", help="skip private repositories (with --prune, also remove them from lists in this file)")
    apply.add_argument("--yes", action="store_true", help="skip confirmation")
    apply.set_defaults(func=cmd_apply)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Re-run `apply` to continue; partial changes are safe to repeat.",
            file=sys.stderr,
        )
        return 130
    except ConfigFailure as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Failure as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
