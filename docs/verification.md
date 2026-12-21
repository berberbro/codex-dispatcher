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
do not contact live GitHub or the LLM.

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
5. Send a small synthetic ZIP using `artifact-send`. Make sure the relay
   ran on GitHub-hosted Linux, the artifact is visible only to readers of
   the private queue, and staging is removed after verification. Pass its
   reference in a task. Retrieve using `artifact-get` into a fresh path and
   compare `shasum -a 256` and `cmp` to the input. Repeat using an intentionally
   wrong hash reference: the file must not appear. Use the relay/sender from
   each end to verify both travel directions. Simulate an interrupted
   send: once the matching staging asset exists, resume with the logged
   transfer ID and original exact bytes, without overwriting the staging key.
6. Review and manually publish a task branch and draft PR in the disposable
   target. Confirm `/status` reports the PR only for its matching head. Push
   a different SHA to the published branch and verify it is no longer reported
   for the old local HEAD. Check exact-head target CI independently.
7. Stop, remove the test staging assets, and delete the synthetic run artifacts
   if policy calls for it. Do not merge, deploy, install persistent startup,
   promote the checkpoint or enable real payments as part of this smoke.
