# Repo Cleaner

A single-file local web UI for tidying up your GitHub repositories — back them up, archive them, make them private, or delete them safely.

## Features

- Lists your repositories and flags cleanup candidates by a configurable regex (test / demo / scratch / playground …)
- Per-repo actions: keep, backup (full `git clone --mirror`), archive / unarchive, make private, delete
- Delete is safe by design: a mirror backup runs first and you must type the repo name to confirm
- Bulk actions with checkbox selection and search/filter
- **No manual GitHub CLI install** — if `gh` is missing, one click downloads it to `~/.repo-cleaner/gh`
- **No terminal needed** — paste a personal access token in the UI instead of running `gh auth login`
- Zero pip dependencies — Python 3.8+ standard library only
- Local-only server: binds to `127.0.0.1`, and every API call requires a per-run token

## Requirements

- Python 3.8+
- git (used for mirror backups)

That's it. `gh` is installed automatically on first run.

## Quick start

```bash
python3 repo_cleaner.py
```

Then open http://127.0.0.1:8765 (your browser opens automatically).

Options:

- `--port 9000` — use a different port (falls back to the next free one)
- `--no-browser` — don't open the browser automatically

Environment variables: `GH_USERNAME`, `BACKUP_DIR`, `CANDIDATE_REGEX`, `PORT`, `NO_BROWSER=1`, `REPO_CLEANER_GH_DIR`.

## Authentication

Pick either:

1. **You already use `gh`** — run `gh auth login` once; the app picks up your existing login.
2. **No terminal** — paste a classic personal access token with `repo` and `delete_repo` scopes into the *GitHub token* field. The token is sent only to the local server process, kept in memory, and never written to disk.

## Where backups go

Default: `~/github-backups/<repo>.git` — bare mirror clones with full history. Change the directory in the UI.

## Security notes

- The server listens on `127.0.0.1` only.
- Every API request must carry the per-run token embedded in the served page.
- The GitHub token field is optional and never persisted.

## License

MIT — see [LICENSE](LICENSE).