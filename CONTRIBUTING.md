# Contributing to CliWeave

Help make native sessions easier to connect, inspect, and recover. Documentation, reproducible protocol fixtures, and small interoperability fixes are useful contributions.

## Start with a concrete case

For a bug, include your OS, Python and official CLI versions, sanitized steps, expected behavior, and actual result. Use synthetic prompts and events whenever possible. Never attach native profiles, authentication files, private histories, or gateway keys.

For a new backend or a protocol change, open an issue describing the consumer, the required behavior, and its permission boundary before implementing a large change. A suggested task in the [community guide](docs/community.md) is a starting point, not an assigned issue or a release commitment.

For a marketplace plugin, start with [Build and publish a plugin](docs/marketplace.md). Submit the JSON source and synthetic matching and non-matching examples. No backend package or install script is needed.

## Local setup

Requires Python 3.11+, stable Rust with Cargo, a C linker and [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/zhouguuyuan/cliweave.git
cd cliweave
uv venv .venv
uv pip install --python .venv/bin/python -e '.[server,dev]'
.venv/bin/cliweave --help
```

## Verify the changed behavior

Choose the relevant batch; each contains at most three test files:

```bash
.venv/bin/python -m pytest -q tests/test_cli.py tests/test_account_cli.py
.venv/bin/python -m pytest -q tests/test_protocol_fidelity.py tests/test_protocol_tools.py
.venv/bin/python -m pytest -q tests/test_process.py tests/test_readonly_isolation.py
```

These tests use local synthetic clients and events. Do not run real generation, log into an account, change host client settings, or restart an active service merely to test a documentation or fixture change. Any live integration test needs an authorized account, workspace, budget, and a clear description of side effects.

Preserve native approvals and organization policies. A missing native completion, permission rejection, quota warning, or truncated stream must not become a synthetic success. See [interoperability](docs/interoperability.md) for the contract and [plugin APIs](docs/plugins.md) for backend extension points.

## Send a focused pull request

- Explain the user-visible outcome and link a reproduction or issue when one exists.
- Include the exact checks you ran and their results; distinguish synthetic coverage from live verification.
- Add a regression fixture for changed behavior and keep private runtime data out of Git.
- Write documentation, help, errors, comments, and prompts in English. Maintain the overview in [README.md](README.md) and detailed account/protocol instructions in the [operations guide](docs/usage.md). Former language-specific paths are compatibility pointers, not separate translations.
- Preserve non-English payloads when they test Unicode behavior. Run `python -m pytest -q tests/test_english_surface.py` when changing user-facing runtime text.

Contributions use the repository's [MIT license](LICENSE). Preserve existing copyright and [source notices](NOTICE).
