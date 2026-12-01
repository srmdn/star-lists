# star-lists

Your GitHub stars, in categories you define — applied to native GitHub Lists from a YAML file.

GitHub Lists have no bulk editor and no config. Clicking 200 starred repos into the
right lists is slow, and the result lives only in your account: you cannot review it,
diff it, or reuse it. `star-lists` reads a YAML file you own, checks it against your
stars, shows you a diff, and applies it through the GitHub API.

No AI. No guessing. Your taxonomy is the source of truth.

## Install

```bash
pipx install git+https://github.com/srmdn/star-lists
```

Or run it without installing:

```bash
uvx --from git+https://github.com/srmdn/star-lists star-lists check
```

## Authenticate

The tool uses your existing `gh` session, so no token is stored anywhere. Creating
lists requires the `user` scope:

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

## Commands

```bash
star-lists check     # validate the file against your stars, list unassigned repos
star-lists plan      # show what would be created or changed, no mutations
star-lists apply     # create missing lists and assign repositories
```

`apply` asks for confirmation first. Use `--yes` for scripts.

## What it changes

- Creates lists that are named in the file but missing on your account.
- Adds repositories to those lists.
- With `--prune`, removes a repository from lists that appear in this file.
- Never touches lists that are not named in the file.
- Never unstars anything.

Re-running is safe: unchanged memberships are skipped.

## Caveats

- Lists only cover starred repositories. Forks are not supported.
- Public lists are the default; pass `--private` to create private ones.
- GitHub Lists are still a public-preview feature, so the underlying API may change.
- Each changed repository costs one API call. GitHub allows roughly 80 content
  mutations per minute, so the first run over a few hundred repos takes minutes.

## Example

[`examples/personal.yml`](examples/personal.yml) is a real taxonomy: 206 starred
repos across 12 lists, including domain-specific ones such as "Quran & Islamic".
It is an example of range, not a default.

## License

MIT
