# Codex Dispatcher

A one-at-a-time bridge from authorized GitHub issues to Codex CLI on Apple
Silicon. It uses the existing **Sign in with ChatGPT** session. Idle means
GitHub API polling only, with no model requests, inbound listener, or separate
LLM API subscription. The Mac must be online and awake.

**Start here:** [macOS setup](docs/install-macos.md) ·
[Architecture and tradeoffs](docs/architecture.md) ·
[End-to-end checklist](docs/verification.md) · [Sample config](examples/config.json)

Use a **dedicated private GitHub repository** for every task, issue comment,
and transfer. This source repo is not the queue. Do not put a private repo
name, task, credential, or artifact in a public issue or commit.

```sh
python3 -m dispatcher --config config.local.json start    # foreground
python3 -m dispatcher --config config.local.json status
python3 -m dispatcher --config config.local.json stop     # second terminal
python3 -m unittest discover -s tests -v
```

## Task protocol

Add the label `codex-dispatch` to a new issue in the private queue. The body
must start with `dispatch-v1` on its own line, followed by a JSON object, not
a Markdown fence. Replace the repo with an exact configured target.

```text
dispatch-v1
{"repo":"example-owner/engine","ticket":"C001","prompt":"Read the repo instructions. Implement C001, run the stated acceptance checks, and leave the result for local review."}
```

Optional `"artifacts"` is a list of up to eight references returned by
`artifact-send`. Inputs arrive in `.dispatcher-inputs/01.bin`, etc., and
are hash-checked. Name their expected formats in the issue, but do not
execute downloaded content.

| New issue comment, exactly | Effect |
|---|---|
| `/followup` then a newline and text | Queue instructions for that task's saved session |
| `/resume` | Continue the same session and checkout |
| `/retry` | After failure, interruption or cancellation, start a new session in that checkout |
| `/cancel` | Cancel active/queued work and clear queued follow-ups |
| `/status` | Report phase, current branch/HEAD, reported tests, and any verified matching PR |
| `/artifact-info output result.zip` | Hash a file already in this task's allowed output folder; no upload |
| `/export output result.zip <sha256>` | Send those exact bytes through the enabled private relay |
| `/retry-export <comment-id>` | Recover a failed/interrupted transfer without creating a new identity |
| `/candidate <exact-HEAD>` | Package a clean completed task for separate hosted approval; no target write |

The body and task pin are captured once; use new comments rather than editing
old ones. Close finished queue issues; closing or removing the label prevents
new turns, but does **not** stop an active turn. Use `/cancel` for that.
After an interruption, failure, or cancellation, old queued turns do not
replay. Send a new `/resume` or `/retry` after the broker stops that turn.
The broker reports test claims as **Codex-reported**, not CI. A clean exit
does not establish ticket acceptance. Review the checkout and publish a task
branch manually or request a hash-pinned candidate for the optional
[isolated hosted draft publisher](docs/publisher-proposal.md). Its workflow
template is not installed. No dispatcher command merges, deploys, promotes
a checkpoint or spends on compute.

## Local monitoring dashboard

The optional [main-account dashboard](docs/dashboard.md) uses a private read-only
monitoring feed; enable scoped GitHub controls separately. No raw session files
or target write credentials are shared.

## Transferring files

Remote export is off by default. When expressly enabled, use the
`output` source (`.dispatcher-outputs/` within the task) or an
operator-configured `legacy` source (a dedicated staged folder for that
issue). Only a single regular file with the authorized SHA-256 is exported;
symlinks, hard links, path traversal, and oversized files are refused. The
private issue gets a run/name/SHA-256 reference, not the file in a comment.
Use [the connector retrieval procedure](docs/verification.md) or the manual
commands below.

```sh
python3 -m dispatcher --config config.local.json artifact-send ./sample.zip
python3 -m dispatcher --config config.local.json artifact-get \
  '{"run":12345,"artifact":"dispatch-0123456789abcdef0123456789abcdef","sha256":"REPLACE_WITH_64_LOWERCASE_HEX"}' \
  ./sample-copy.zip
```

The sender first places an opaque file in a private prerelease staging slot;
a GitHub-hosted workflow verifies SHA-256 and publishes a short-lived Actions
artifact. The sender verifies the downloadable bytes before removing staging.
The receiver verifies the same digest and never extracts the file *inside*
the artifact (including when it is itself a ZIP). The hosted workflow is a
template in this PR and is not installed or triggered here.
