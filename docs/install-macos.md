# Install on Apple Silicon macOS (after review)

Do not do this on the main macOS login: create a dedicated, non-admin Mac
user with no personal files, cloud credentials, SSH keys, MCP integrations
or repository write credentials. Keep the Mac awake and the user signed in
while the foreground dispatcher is running. There is no launch agent to load.
Do not paste tokens into GitHub issues or ChatGPT.

## Local prerequisites

Install Apple command-line tools if needed (`xcode-select --install`).
With Homebrew installed and its Apple Silicon PATH configured:

```sh
uname -m                       # arm64, not an Intel/Rosetta shell
brew install python gh
brew install --cask codex
python3 --version              # at least 3.11
gh --version
codex --version
command -v codex gh git
umask 077
export CODEX_HOME="$HOME/.codex-dispatcher"
codex login                    # Sign in with ChatGPT; not an API key
codex login status
```

The CLI requires `exec --ignore-user-config` and
`exec resume --ignore-user-config --output-schema`. Check their `--help`
and use a version with those switches; the broker does not fall back to a
less restrictive mode. Do not set project directories to always trust and
do not install third-party Codex extensions for this account.

## Create the private control repository

1. In GitHub, prepare a dedicated **private** queue with Issues and Actions
   enabled, a real `main` branch, and the `codex-dispatch` label. Do not
   make any repo public after storing issues or artifacts in it. Keep access
   limited to named operators; protect `main` and limit edits to the relay.
2. After review and explicit approval to install, copy
   [the relay template](../examples/dispatcher-artifact.yml) to
   `.github/workflows/dispatcher-artifact.yml` **in the private queue only**.
   Review the workflow independently and get it onto the queue's default
   branch by the normal approval process. Do not register a self-hosted runner.
3. Using an operator credential with Contents write on the **private queue
   only**, make an empty staging prerelease. This is a transfer slot, not a
   checkpoint promotion or published model:
   ```sh
   gh release create dispatcher-transport -R OWNER/PRIVATE-QUEUE \
     --target main --prerelease --title "Private dispatcher staging" \
     --notes "Temporary opaque transfer assets. Do not attach production secrets."
   ```
4. Add the private queue to the connector used by the engineering-manager
   ChatGPT conversation. It needs issues access to create labeled requests
   and comment. It needs Actions read to see runs; use the approved local
   credentials for moving binary files. If its connector cannot upload
   local bytes, an authorized operator runs the transfer CLI; the issue
   transports the resulting reference, not the file.
5. Give the polling process a fine-grained GitHub credential (export as
   `GH_TOKEN` in the broker terminal only, not in shell history or config):
   Issues read/write on the queue, Contents read on the target repos (HTTPS
   clone), Actions read on the queue, Pull requests read on targets, and
   metadata read. Depending on GitHub's per-token scope layout, use a
   dedicated minimally privileged GitHub user if practical. For occasional
   `artifact-send`, use a separate credential scoped only to the queue with
   Contents write and Actions read/write; do not start the daemon with that
   credential. Store tokens in an approved secure store, not files visible
   to a worker account. Do not `gh auth login` with a broad account in the
   dedicated worker account. No credentials go into task prompts.
6. Copy `examples/config.json` to gitignored `config.local.json`. Replace
   all placeholder IDs and names, including the two initial target entries
   (one Python engine and one Node product). Check identities using a
   suitably scoped operator credential:
   ```sh
   gh api user --jq .id
   gh api users/AUTHORIZED-LOGIN --jq .id
   gh api repos/OWNER/PRIVATE-QUEUE --jq '{id,full_name,private,default_branch}'
   gh api repos/OWNER/ENGINE --jq '{id,full_name,private,default_branch}'
   gh api repos/OWNER/APP --jq '{id,full_name,private,default_branch}'
   ```
   Set `reporter_user_id` from the daemon credential and
   `authorized_user_ids` from the humans allowed to submit. Match binaries
   to `command -v`, set the reviewed Git authorship, and prepare required
   Python/Node dependencies on the machine before beginning a task. Codex
   shell network is off; the workflow will not install dependencies or make
   unsandboxed changes for you.

Use the README commands to start, stop and check status. Shut down if you
remove GitHub access, rotate the token, or suspect the queue was changed.

## Optional issue-driven export

Leave `enable_exports` false until the private relay and a dedicated
**queue-only** token are approved. To enable, use `enable_exports: true`
and supply that token as `DISPATCHER_RELAY_TOKEN` only to the broker.
Its permissions are Contents read/write and Actions read/write on the
private **control repo only**, not on either target. It is not passed to Codex
or used to clone a target. Do not reuse any target write token. Keep the
queue default branch protected and the account locked down. This is not a
privilege boundary against a hostile same-user process; never run untrusted
projects in the dispatcher account.

To make a one-off legacy ZIP available after separately approving its export,
set `legacy_export_root` to a dedicated local directory (not a home or
downloads directory). Under that root, create `task-<queue issue number>`
and **copy** the one approved ZIP there as a regular file. Don't link it
from elsewhere. Use `/artifact-info legacy filename.zip`, review the hash,
then `/export legacy filename.zip SHA256`. No personal directory is searched.
For task products, use `output` in place of `legacy`; Codex saves them in
the task's gitignored `.dispatcher-outputs`. Manual transfer remains available.

For a failed/interrupted transfer, check the GitHub run and relay staging
slot, then issue `/retry-export <original request comment ID>`. Retrying uses
the pinned bytes and stable identity. An unacknowledged workflow launch is
never blindly dispatched again. If no run exists after investigation, use a
new explicit command with the same reviewed digest. If a completed Actions
run failed, rerun it in GitHub only after addressing its failure and before
retrying the issue command. Clean up staging and local snapshots of
completed tasks according to your retention rules.

## Local review and manual draft PR

After a completed turn, inspect the checkout at
`<state_dir>/task-ISSUE/repo`. Review all changes and tests before staging.
Some Codex sandbox versions do not allow writes to Git metadata; if needed
commit reviewed files on the assigned branch manually. Never stage
`.dispatcher-inputs` or sensitive output. The clone is shallow, so for a
cleaner review you can export the reviewed commits/patch into a separate
trusted authenticated clone at the reported base. If the base moved,
reconcile changes there and re-run the target checks. Push only the verified
`dispatch/...` branch and open a draft PR from your normal authenticated
environment, never from the broker credential. If the reported branch and
HEAD match, `/status` verifies the PR URL. Do not merge or promote anything
without the founder's explicit approval and the target's exact-head CI.

To use optional remote draft publication without write credentials on the Mac,
follow the [separate hosted installation and approval design](publisher-proposal.md)
after review. Do not install it alongside the default local setup.
