# Contributing

Dirigentenstab is a small application for one owner. Small, complete changes are the easiest to merge. For anything larger than a fix, open an issue first.

## Before you start

- [spec.md](spec.md) says what the product does and deliberately does not do. A change that adds, removes or alters described behavior updates `spec.md` and the affected docs in the same pull request.
- [AGENTS.md](AGENTS.md) holds the rules for AI assistants and the project's design preferences. They apply to human contributions too; its delivery and deployment steps are for the maintainer's agents.
- Report a vulnerability privately, not in a public issue or pull request: see [SECURITY.md](SECURITY.md). [docs/SECURITY.md](docs/SECURITY.md) describes the security boundaries.

## Setting up

Linux with Python 3.12. CloudStack and a model provider are not needed: the tests use local fakes.

```sh
git clone https://github.com/candlelightner/dirigentenstab.git
cd dirigentenstab
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock -r requirements-test.lock
python -m pip install --no-deps --no-build-isolation -e .
```

## Checks

```sh
ruff check .
python -m pytest -q -m 'not browser and not live'
```

For UI changes, also run the real browser tests, at desktop and mobile sizes, with at most 2 workers:

```sh
python -m playwright install --with-deps --only-shell --no-remove chromium
python -m pytest -q -m browser tests/test_browser.py -n 2 --timeout=120 --basetemp=browser-results
```

If a change is visible in the images of the README, retake them with `python scripts/readme_images.py` and look at each one; [docs/TESTING.md](docs/TESTING.md#images-of-the-readme) says how they are made.

Every fix needs a test that fails without it, where practical. [docs/TESTING.md](docs/TESTING.md) explains the test layers, known timing problems and how to change the locked dependencies.

## Branch and pull request

1. Branch off `main` as `fix/<topic>` or `implementation/<topic>`, preferably in its own worktree: `git worktree add ../dirigentenstab-<topic> -b fix/<topic> origin/main`.
2. Keep the diff to one topic. Database changes are a new numbered file in `dirigentenstab/migrations/` and keep existing data.
3. Open a pull request against `main`. Its title becomes a line of the release notes, so say what changes for the user. The label `enhancement`, `bug` or `documentation` puts it into that section; a maintainer adds it if you cannot.
4. The `test`, `container` and `chromium` checks must pass.

Merging a version change in `pyproject.toml` publishes `ghcr.io/candlelightner/dirigentenstab:<version>` and creates its release tag; pushing an explicit version tag also works. Neither deploys anything to a host.

Never commit secrets, `.env`, databases, logs, host names, addresses or other details of a real installation.

## What will not be accepted

- A second permission layer beside CloudStack: its domains, accounts, roles and quotas decide what an agent may do with the infrastructure.
- A code-execution or "code mode" tool interpreter in the hub.
- A `list_vms` tool or a VM inventory in the agents' context.
- VM lifecycle buttons in the informational VM list, dry-run previews of destructive actions, or anything else `spec.md` excludes.
- Skills or default prompts that change how agents behave without being asked for. They ship as optional features only.
- Unrequested options, wrappers and abstractions, or a new dependency for something a few lines do.

Contributions are licensed under the [MIT license](LICENSE).
