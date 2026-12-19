# Build and publish a plugin

A plugin is one readable JSON file. CliWeave evaluates its conditions locally. A `request` rule can reject a new session; a `usage` report selects aggregate records on demand. Manifests cannot supply scripts, Python packages, HTML, URLs or native commands. Capability hooks enable specific built-in operations instead of evaluating conditions.

## Capability plugins

Install by catalog ID, then enable. Only one provider of each capability can be enabled. These manifests omit `when`; use `run`, not `test`.

```sh
cliweave plugin install egress-nodes
cliweave plugin enable egress-nodes
cliweave plugin run egress-nodes
cliweave plugin install login-status
cliweave plugin enable login-status
cliweave plugin run login-status
cliweave plugin install weekly-guard
cliweave plugin enable weekly-guard
cliweave plugin deploy weekly-guard ACCOUNT --features auth_review
cliweave plugin deployments weekly-guard
cliweave plugin undeploy weekly-guard ACCOUNT
```

- Network: manage nodes in Accounts. Accounts can bind one fixed node or rotate randomly across the imported node pool on every new native session, with a stable per-account locale/timezone profile and failed-node fallback. Disabling management preserves existing routing.
- Onboarding: read only aggregate status from the local loopback service (default port 18765). Use official interactive sign-in separately.
- Account policy: replace ACCOUNT with a registered Codex ID. Assign `auth_review` to flag an unconfirmed sign-in without deleting anything. Assign `auto_reset` alone or comma-separated with `auth_review` **only if you authorize irreversible credit use**. The server checks every 300 seconds by default. Running the plugin manually also executes the policy. Only known account-wide 10,080-minute windows strictly below 50% with a verified available credit qualify. A pending redemption blocks repeat automated attempts for that window; check native status after an interrupted request. After a successful managed Codex sign-in, an enabled account-policy plugin assigns both features to that account; failed, cancelled, expired, or unconfirmed sign-ins never do. Disable the plugin to pause all assignments; uninstall to remove them.

## Rule plugins

 To embed a model backend in another application, see the separate [backend API](plugins.md).

## Try the marketplace

Connect to the local console with the management key and open **Plugins**. Search the bundled catalog, expand **View source**, then choose **Install** and **Enable**. Try **Failed turns → Run report**. An empty report means no matching rows, not proof of successful generation. **Import JSON** installs a local file without waiting for a release. Local author and license fields are self-declared, not verified identities.

New installs and updates are **disabled**. Request rules apply to every client using this instance. Inspect the actual `when` conditions, not just the description. Disable a rule to stop applying it immediately; uninstall to remove its saved copy. Neither operation deletes native profiles, routes or usage. There is no automatic download, update, paid marketplace or public service.

## Make your first rule

Run these commands from a writable directory with CliWeave installed. The temporary home keeps tests separate from any running service. The example never starts a model.

```sh
export CLIWEAVE_HOME="$(mktemp -d)"
cliweave plugin init my-plugin
cliweave plugin validate my-plugin.json
cliweave plugin test my-plugin.json '{"max_tokens":8192}'   # matched: false
cliweave plugin test my-plugin.json '{"max_tokens":8193}'   # matched: true
cliweave plugin install --file my-plugin.json
cliweave plugin enable my-plugin
cliweave plugin list
cliweave plugin disable my-plugin
cliweave plugin uninstall my-plugin
cliweave plugin install failed-turns
cliweave plugin enable failed-turns
cliweave plugin run failed-turns
unset CLIWEAVE_HOME
```

`init` creates a file without overwriting one. Use `init my-report --hook usage` for a report, and `cliweave plugin schema` to export the Draft 2020-12 manifest schema. `validate` checks the real loader. `test` uses the runtime evaluator and requires at least the fields mentioned in `when`; a non-match is a valid result, not a command failure. These developer commands do not open the account database. To administer a specific instance, use `cliweave plugin --home /path/to/instance list` and the same `--home` before other actions.

## Manifest API 1

For example, reject only **streaming** requests that ask for more than 2,048 output tokens on the `review` alias:

```json
{
  "api_version": "1",
  "id": "review-stream-limit",
  "version": "1.0.0",
  "name": "Review stream limit",
  "author": "Example contributors",
  "license": "MIT",
  "description": "Reject review streams requesting more than 2,048 output tokens.",
  "hook": "request",
  "when": {
    "alias": {"const": "review"},
    "stream": {"const": true},
    "max_tokens": {"exclusiveMinimum": 2048}
  }
}
```

All fields are required. Use UTF-8 JSON up to 16 KiB, a unique lowercase ID (2–63 letters, digits or hyphens, starting with a letter), and a numeric `major.minor.patch` version. Use the schema for exact field and license limits. All fields and operators in `when` must match. Use `const` for equality or `enum` for alternatives. Integers also support `minimum`, `maximum`, `exclusiveMinimum` and `exclusiveMaximum`. Empty rules, unknown fields, regular expressions and schema references are rejected.

| Hook | Event fields | Effect |
| --- | --- | --- |
| `request` | `alias` (string), `stream` (boolean), `max_tokens`, `message_count`, `tool_count` (integers) | First match by ID returns HTTP 403 `plugin_denied` before route selection or native startup. |
| `usage` | `account_id`, `alias`, `outcome` (strings), `count` (integer), `incomplete_usage` (boolean) | Return up to 100 most recently updated matching groups and the total number of groups. |

Request fields come from the validated, normalized Messages, Responses or Chat Completions request. Counts reflect coalesced messages and declared tools. A requested token limit is **not** a hard spending or output cap. Rules do not interrupt tool results returning to an active session. They cannot approve tools, change routing, read prompts or credentials, or affect direct in-process backend use.

Usage is grouped by account, alias and outcome (`success`, `failed`, `start_failed`, `tool_use`). `incomplete_usage` means at least one call in the group lacks a complete token report; reported zeros are not missing. A blocked request creates no usage row. See the [bundled sources](../cliweave/marketplace).

## Publish and update

1. Edit the source, replace the author placeholder, explain the effect and test a match and a non-match. Never put credentials, real account identifiers or private data in a plugin.
2. To distribute independently, share the JSON source with its license. For the bundled catalog, submit `cliweave/marketplace/<id>.json` under this repository's MIT terms in a pull request, with synthetic examples. No separate index or server registration is needed.
3. Run `python -m pytest -q tests/test_marketplace.py` with the server and dev extras. Maintainers review the ID, license, behavior and fixtures before merging. A merged plugin ships in the next package containing that file, not instantly on existing installations.
4. To update, increase the version. Installed snapshots stay pinned until explicitly replaced. Disable the plugin, use **Update** after upgrading CliWeave or re-import a local file, review and re-enable. The CLI uses `install` again. A local file cannot replace a catalog ID. For rollback, disable and uninstall the new version, then reinstall a trusted previous local file or restore the previous CliWeave package for a catalog version. Up to 128 plugins can be installed per instance.

## Management API

Use the existing management key, never an inference key. Under `/v0/management/plugins`, `GET` lists bundled and installed manifests; `POST` accepts `{"id":"failed-turns"}` or `{"manifest":{...}}`. `PATCH /{id}` accepts `{"enabled":true,"version":"1.0.0"}` using the installed version. `POST /{id}/run` runs an enabled usage or account-policy action. `GET /{id}/report` reads the last account-policy report without running checks or consuming reset credits; before the first run it returns `{"ran":false,"report":null}`. `DELETE /{id}` removes the installed snapshot. Requests cannot specify package URLs, commands or server file paths. A successful managed Codex sign-in reports a separate `policy_deployment` result; authentication remains successful if policy assignment fails or the plugin is disabled.

## Design references

The reviewable catalog follows the submission pattern of [Espanso Hub](https://github.com/espanso/hub) (MIT) and the [Obsidian community registry](https://github.com/obsidianmd/obsidian-releases) (directory model only, no release downloads or copied registry content). The existing [jsonschema](https://pypi.org/project/jsonschema/) dependency (MIT) validates and evaluates the restricted predicates. [Pluggy](https://github.com/pytest-dev/pluggy) (MIT) would run third-party Python in the host; [Extism](https://github.com/extism/python-sdk) (BSD-3-Clause SDK) would require a separate Wasm runtime. Neither is needed for these two data-only hooks.
