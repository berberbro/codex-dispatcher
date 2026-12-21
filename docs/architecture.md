# Architecture

| Option | Benefits | Constraints |
|---|---|---|
| Polling broker + hosted relay | One small local process, freezes on laptop sleep, no inbound ports. Testable state transitions and explicit allowlists. Only GitHub calls while idle. | Slight startup latency; private Actions needs minutes and storage; upload briefly stages bytes in a private release. |
| Private self-hosted Actions runner | Native workflow queue and artifact upload straight from the Mac; no staged release asset; outbound connection only. | More maintenance and job scheduling policy. Anyone who can change an eligible workflow may gain execution on a persistent personal Mac. Disable PR/fork jobs and isolate a dedicated runner if chosen later. |

**Decision:** Start with polling. Use a GitHub-hosted, manual-only relay
for artifacts and keep Actions workflows off the laptop. GitHub documents
the [security risks of persistent runners](https://docs.github.com/en/actions/reference/security/secure-use)
and [artifact access and retention](https://docs.github.com/en/actions/concepts/workflows-and-actions/workflow-artifacts).
The [Actions artifact REST surface](https://docs.github.com/en/rest/actions/artifacts)
allows remote downloads, not arbitrary third-party uploads into a completed
run, hence the temporary staging step. Each transfer uses only the scoped
private queue and a single opaque file. Hosted Actions uses its own
minutes and storage limits. Check the included quota before enabling this;
neither the installer nor broker enables an overage.

## State and trust boundaries

1. GitHub is the request authority. Every poll verifies exact repository name,
   numeric identity, private visibility and default branch. Issues must carry
   the dedicated label and an exact JSON envelope from an allowlisted GitHub
   numeric user ID; comments must be explicit, unedited commands from those IDs.
   Do not allowlist general contributors. When using the founder's account via
   a connector the GitHub API sees the same numeric identity; this is not a
   separate privilege or approval channel.
2. One process holds a POSIX lock across work, with the lock descriptor
   inherited by Codex. A private journal records request, seen comments,
   branch, turn, session and outbox. The accepted snapshot persists before
   running; interrupted work is never silently replayed. Restart discards
   queued continuations already seen before the recovery boundary. Cancellation,
   failure and local stop enforce a new explicit resume/retry. A result event
   marker deduplicates retries after lost GitHub response (not a distributed
   exactly-once guarantee); startup recovers a session ID from bounded local
   JSONL if available.
3. The broker clones the allowlisted private target's configured base, removes
   the remote and uses a branch per issue. Git uses the broker's scoped
   credential helper only for clone. No broker GitHub variables, API keys,
   SSH agent or personal shell environment are forwarded to Codex. The Codex
   worker gets the locally authenticated ChatGPT home and a restricted
   `workspace-write` sandbox with sandbox network access off, no approval
   escalation and user config/hooks disabled. Test definitions are guidance
   to Codex, never executed by the broker. Use the dedicated macOS account in
   setup, with no personal credentials in the filesystem or keychain.
   This is for trusted engineering work, **not** isolation for hostile
   repositories, agents or users. Workspace-write is not a read sandbox;
   don't rely on environment filtering to protect other credentials on a
   shared user account. An untrusted user must not have write access to the
   control workflow, config, local state, or the target base.
4. Comments carry only broker-generated state, validated refs and constrained
   test statuses. Raw prompts, artifacts, model/Codex output and tokens stay
   outside comments. PR reporting checks the target repository, exact branch,
   and current HEAD. A human reviews and requests draft publication manually or via a separate
   human-gated hosted job. The Mac broker never writes to target repos.
5. Explicit exports use a separate queue-only credential and run between
   Codex turns. Each source is one filename within a fixed task output or
   separately installed legacy staging root. Every directory and file is
   opened without following links; the broker verifies regular-file identity,
   link count, byte cap and the authorized digest across a private snapshot.
   A stable transfer ID, persisted launch intent and receipt allow retry
   without repeating an indeterminate dispatch. Artifact transfer sends a temporary file to a UUID-named private release
   asset. The relay verifies the bytes, publishes exactly one `payload.bin`,
   and retains it for seven days. The downloader checks run metadata,
   repository, branch, workflow, result, archive (when GitHub supplies a
   digest) and the required SHA-256 of the file. It refuses extra members,
   directories, links, oversized members and overwrites. Treat nested ZIPs
   and the hash-pinned payload as still untrusted content. An Actions digest
   authenticates bytes against a trusted reference, not publisher intent.

## Recovery and limits

- On `/cancel` or local `stop`, the worker stops the Codex process group
  with TERM then KILL, verifying live members of the exact process group
  using the system process listing and reaping the direct child. If cleanup
  cannot be verified, the task is interrupted and a persistent marker blocks
  all new turns and exports, including after restart. Stop the broker, inspect
  the recorded process group locally (and any escaped descendants), and seek
  operator review of the journal before recovery. Do not remove the marker
  or journal merely to resume work. A clone or download already in progress can finish or
  time out before cancellation completes; no Codex start after cancellation
  is observed. Sleep halts polling. Normal timeout is configured per turn.
- On a crash leave the lock/state and checkout in place. If status still shows
  locked, wait or inspect the old process from the Mac before starting again;
  never remove a live lock file. If a subprocess escaped its group or
  explicitly closed inherited descriptors, inspect it before resuming.
- Stop and restart with the same journal to recover. `interrupted` waits
  for an explicit command; use `/retry` when no session was recorded. Keep
  old logs local, prune finished task directories only after back up and stop.
- Close finished queue issues and keep the open queue small (about ten is a
  good initial limit). Long-lived queues, multiple Macs, durable distributed
  leases, unattended branch/PR writing and live streaming are out of scope.
- The relay has a 1 GiB hard cap per file; the example caps the adapter at
  512 MiB. Use approved, separately hashed chunks above the cap. The sender
  needs room for the input, its snapshot and verification download. Never
  transfer sensitive data to a repo with a broad reader list.

Review the separate [hosted publisher and its inactive template](publisher-proposal.md).
