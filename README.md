# Repo Cleaner

A local web UI for listing, backing up, archiving, changing visibility, and deleting GitHub repositories.

## Features

- Lists all loaded repositories with a search box
- Per-repo actions: keep, back up, archive / unarchive, make private, delete
- Delete is per repository: type the full `owner/repo` to confirm
- Bulk backup, archive, and make-private actions with checkbox selection and search/filter
- **No terminal needed** — paste a personal access token in the UI instead of running `gh auth login`
- Zero pip dependencies — Python 3.8+ standard library only
- Local-only server: binds to `127.0.0.1`, and every API call requires a per-run token

## Requirements

- Python 3.8+
- Git, Git LFS, and GitHub CLI (`gh`) installed from trusted sources and available on `PATH`. The app does not install software.

## Quick start

```bash
python3 repo_cleaner.py
```

If the browser doesn't open automatically, use the **full launch link** from the terminal, including its `#` fragment. Keep it private and reopen it after a refresh or when opening a new tab.

Options:

- `--port 9000` — use a different port (falls back to the next free one)
- `--no-browser` — don't open the browser automatically

Environment variables: `GH_USERNAME`, `BACKUP_DIR`, `PORT`, `NO_BROWSER=1`.

## Authentication

Pick either:

1. **You already use `gh`** — run `gh auth login` once; the app picks up your existing login.
2. **No terminal** — paste a classic personal access token with `repo` and `delete_repo` scopes into the *GitHub token* field. The token is sent only to the local server process, kept in memory, and never written to disk.

Changing the owner or GitHub token clears the loaded list. Reload it before acting.

## Backups and deletion

Choose **Back up** to save one folder under `~/github-backups/owner-<owner>/repo-<repo>/` by default. Use a backup directory only you can write to.

- `repo.git` contains the Git mirror and downloaded LFS objects. `wiki.git` contains the wiki mirror when enabled.
- JSON files contain repository details, issues (if enabled), pull requests, conversation comments, reviews, and releases. Release files are stored under `release-assets/`; `releases.json` maps the saved files to their original names. `manifest.json` summarizes the backup.
- If an enabled wiki can't be read, the backup stops. If you know the wiki is unused, disable it on GitHub and retry. Access errors, failed downloads, and failed verification stop deletion as well.

This is a recovery export, not a one-click restore or a complete GitHub snapshot. It doesn't include linked attachments in discussions, GitHub Discussions, Actions artifacts, secrets, or all settings. The code and wiki mirrors can be pushed to new remotes; metadata JSON is for reference or a separate import. The app checks the repository ID again before deletion, but GitHub's delete endpoint takes a name. Avoid editing the repo, pushing, renaming, or transferring it while the backup runs.

## Security notes

- The server listens on `127.0.0.1` only.
- Every API request requires the per-run token from the launch link; the server does not put it in the served page. The server validates the loopback Host and port and checks Origin on browser POSTs. Do not expose the app through a proxy or tunnel.
- The GitHub token field is optional and never persisted.

## Tests

Run `python3 -m unittest -v`. Tests use local Git fixtures and mock GitHub operations; they don't mutate any remote repository.

## License

MIT — see [LICENSE](LICENSE).