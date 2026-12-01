# star-lists

Your GitHub stars, in categories you define — applied to native GitHub Lists from a YAML file.

GitHub Lists have no bulk editor and no config. Clicking 200 starred repos into the
right lists is slow, and the result lives only in your account: you cannot review it,
diff it, or reuse it. `star-lists` reads a YAML file you own, checks it against your
stars, shows you a diff, and applies it through the GitHub API.

No model calls, no API keys. Your categories are the config, and the same file
always produces the same lists.

## Requirements

- Python 3.12+
- [GitHub CLI](https://cli.github.com) (`gh`), authenticated
- The `user` token scope (see below)

## Install

```bash
pipx install git+https://github.com/srmdn/star-lists
```

Or run it without installing:

```bash
uvx --from git+https://github.com/srmdn/star-lists star-lists check
```

From a clone, `python3 star_lists.py` works the same way (needs `pyyaml`).

## Authenticate

`star-lists` never sees or stores your token. It uses your existing `gh` session;
`gh` keeps the credential in your system keyring, or its own config file when no
keyring is available. Creating lists requires the `user` scope:

```bash
gh auth refresh -h github.com -s user
```

## Configure

```bash
cp categories.example.yml categories.yml
```

```yaml
lists:
  - name: AI coding agents
    description: Coding agents, harnesses, and orchestration.
    repos:
      - anthropics/claude-code
      - anomalyco/opencode

  - name: Self-hosted
    description: Tools I run on my own server.
    repos:
      - nextcloud/server
```

A repository may appear in more than one list. Every repo must already be starred.

`categories.yml` is the default. `categories.yaml` is used if the `.yml` file is
missing. Use `--config PATH` before or after the subcommand for anything else.

## Quick start

After install and auth, only one command changes anything. `check` and `plan` are
optional read-only previews.

```bash
cp categories.example.yml categories.yml   # skip if already done
star-lists check                            # optional: validate against your stars
star-lists plan                             # optional: see the diff
star-lists apply                            # create lists and assign repositories
```

`apply` asks before mutating. Use `--yes` for scripts. Re-running is safe:
unchanged repositories are skipped.

## Commands

```bash
star-lists check     # validate the file against your stars, list unassigned repos
star-lists plan      # show what would be created or changed, no mutations
star-lists apply     # create missing lists and assign repositories
```

`--public-only` leaves private repositories out of `plan` and `apply`. With
`--prune` it also removes them from the lists this file defines. Lists whose only
configured repositories are private are not created; they are reported as
skipped.

`apply` asks for confirmation first. Use `--yes` for scripts.

Exit codes: `0` success, `1` config or partial failure, `2` environment, API, or
usage failure.

## Try it safely

Use a throwaway list and a config outside the repository, so your real taxonomy is
untouched. Replace the two example repositories with repos you have starred. The
commands below use `/tmp`; on Windows, use any path outside the repository.

```bash
cat > /tmp/categories.test.yml <<'YAML'
lists:
  - name: ZZ test
    description: Temporary list for trying star-lists.
    repos:
      - REPLACE/ME
      - REPLACE/ME-TOO
YAML

star-lists plan --config /tmp/categories.test.yml
star-lists apply --config /tmp/categories.test.yml
```

`plan` should report one list to create and two repositories to update. This is an
excerpt; the real output also lists unassigned stars and per-repo changes.

```
Lists to create:              1
  + ZZ test
Repositories to update:       2
Memberships:                  +2 / -0  (removals need --prune)
...
```

If `ZZ test` already exists from an earlier attempt, expect 0 lists to create.

After `apply`, the list appears on `https://github.com/USERNAME?tab=stars`. Run
`plan` again: the counts should all be 0. The list is public by default; add
`--private` to `apply` if you would rather keep it off your profile while testing.
Delete the list from the GitHub UI when you are done.

Do not use `--prune` with a config that names an existing list but contains only
some of its repositories: the missing ones would be removed.

## What `apply` changes

- Creates lists named in the file that are missing on your account (unless
  `--public-only` leaves the list with no public repositories).
- Sends one update per repository, merging additions and removals into a single
  final state. A repository that moves between two lists is handled in one call.
- Preserves memberships in lists that the file does not name.
- Never unstars anything.

`--prune` removes a repository from lists that appear in the file but no longer
contain it. Without `--prune`, existing memberships are kept and only additions
are applied.

Changing a list `description` in the file does not rename or update an existing
list. The name is the identity; rename on GitHub if needed. A name that differs
from an existing list only by letter case is refused rather than duplicated.

Repositories that are not starred (or were deleted upstream) are skipped with a
warning; `check` fails on them, `apply` does not.

## Privacy

The tool reads every starred repository, including private ones, because that is
what the GitHub API returns to you.

No model provider is involved. Repository data goes only to the GitHub API you
are already authenticated against.

- Private repositories added to a public list stay hidden from people who cannot
  read the repository. GitHub enforces that; the list page does not render them.
- Their names do live in `categories.yml`. Keep that file out of Git and out of
  shared folders. It is ignored by default in this repository.
- `check` reports how many configured repositories are private. Use
  `--public-only` to exclude them from `plan` and `apply`.

## Safety

- `check` and `plan` are read-only.
- `apply` shows the diff and asks before mutating.
- Removals are limited to lists defined in the file.
- Re-running is safe: unchanged repositories are skipped.

`apply` re-reads your lists after creating them, before assigning repositories.
GitHub has no per-repository membership query, so edits made in the web UI while
a long run is in progress can be overwritten. Avoid editing lists until it ends.

## Caveats

- Lists only cover starred repositories. Forks are not supported.
- Public lists are the default. List names and descriptions from your YAML are
  published verbatim on the list page; pass `--private` to create private ones.
- GitHub Lists are still a public-preview feature, so the underlying API may change.
- Each changed repository costs one API call. GitHub allows roughly 80 content
  mutations per minute, so the first run over a few hundred repos takes minutes.

## Example

[`examples/personal.yml`](examples/personal.yml) is a real taxonomy: 203 public
repos across 12 lists, including domain-specific ones such as "Quran & Islamic".
It is an example of range, not a default.

The example contains public repositories only. If your own `categories.yml`
references private repositories, keep that file out of Git (it is ignored by
default).

## Development

```bash
python3 -m unittest discover -s tests
```

## License

MIT
