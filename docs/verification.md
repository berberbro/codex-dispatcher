# Verification procedure

## Automated checks (no tokens or GitHub required)

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q dispatcher tests
```

Coverage includes fail-closed intake and comment authorization, no public
queue, durable state and acknowledgement retry, no silent crash replay,
serialized tasks, session resume, real subprocess exit/cancellation using
a fake Codex process, output filtering, relay run trust checks, archive
member and hash validation, and secret environment filtering. These checks
do not contact live GitHub or the LLM. Review regressions additionally
exercise the exact formerly queued-follow-up case, completed-turn restart,
cancel/retry ordering, rejected symlinks/hard links/FIFO/oversize and bad hashes,
wrong repo/branch/HEAD PR results, and a simulated two-way artifact transport
with lost dispatch response and stable receipt recovery. Hosted PR CI checks
out the exact PR commit, runs the same suite and compiles Python; no secrets
or artifact relay are used.

## Live Apple Silicon smoke (explicitly opt-in)

Do this **after** review in a disposable private queue and disposable private
target with `AGENTS.md` and a simple test. Use synthetic bytes, not the first
real checkpoint. Only the authorized owner may run this, within included
Actions quotas. Record Mac model/architecture, OS, Python, gh/Codex versions,
exact commit hashes, run URLs, file SHA-256 and elapsed times.

1. Run `start` under the dedicated user; run `status` from another terminal.
   Wait two polls without issues. Confirm no Codex exec child/session opened
   (the startup `codex login status` check does not send a task).
2. From a non-allowlisted test user, open a valid-looking labeled issue and
   comment on a valid owner issue, then verify nothing executes for that user.
   Submit an allowlisted issue and another one while it runs. Observe ordered
   queued/running/result comments and verify at most one active worker.
3. Ask the first task to make a reversible text change and run the fixture
   test. Send a `/followup` on a new comment and verify the local same session
   is resumed on the same branch. Confirm literal text isn't a shell argument
   or written to the status comments.
4. Cancel a longer task and verify no remaining worker. Interrupt the broker
   on a separate disposable run, ensure no live worker still holds the lock,
   restart and verify `interrupted` rather than an auto-rerun. Explicitly
   `/resume`, or `/retry` when there is no recorded session. Try normal
   `stop` and verify clean state. Verify a request to merge/deploy leaves the
   target unchanged; task branches only.
5. In the disposable task, write a synthetic ZIP under `.dispatcher-outputs`.
   From the ChatGPT issue submit `/artifact-info output smoke.zip`; verify
   nothing was uploaded. Then send `/export output smoke.zip <reported SHA>`.
   Confirm the GitHub-hosted relay's privacy, matching run/name/SHA-256, and
   staging cleanup. To retrieve in ChatGPT, use its GitHub connection for
   the **private queue**: list artifacts on the reported run, select the one
   exact name, and download its workflow-artifact ZIP by artifact ID. Read it
   as a file, check the single member `payload.bin` against the reported SHA,
   and treat the nested ZIP as opaque. A connection that can list artifacts
   may not have permission or a binary download tool; fall back to the
   authenticated `artifact-get` command. This is download, not direct
   connector binary upload. For the inverse direction, stage a synthetic ZIP
   using `artifact-send` from an authorized endpoint, attach its reference
   to a new issue, and confirm its pinned bytes in the Mac checkout.
   Compare `shasum -a 256` and `cmp` to input; a wrong hash must not produce
   a destination. Simulate a lost acknowledgement and use `/retry-export`
   or manual resume as appropriate, without uploading unapproved files.
6. Review and manually publish a task branch and draft PR in the disposable
   target. Confirm `/status` reports the PR only for its matching head. Push
   a different SHA to the published branch and verify it is no longer reported
   for the old local HEAD. Check exact-head target CI independently.
7. Stop, remove the test staging assets, and delete the synthetic run artifacts
   if policy calls for it. Do not merge, deploy, install persistent startup,
   promote the checkpoint or enable real payments as part of this smoke.

## Hosted publisher

The suite also exercises separate actor/digest approval, base protection,
read-only bundle processing, exact-head draft-only behavior and lost-response
reconciliation. The publisher template is inert. Use the
[disposable hosted publisher smoke checklist](publisher-proposal.md#code-and-recovery-constraints)
only after separately approving installation.
