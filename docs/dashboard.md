# Local dashboard for the main Mac account

The worker stays in its dedicated non-admin account. A separate, optional
dashboard runs in the main login and reads a small JSON snapshot. It shows
the worker heartbeat, task state, recent event types, elapsed time,
checkout HEAD, changed-file/diff-stat summary, reported tests, output file
names and sizes, and verified relay references. It is not a terminal,
raw-log viewer, full diff viewer, artifact extractor or remote shell.

No model requests occur for monitoring. The dashboard refreshes every three
seconds; the broker tries to publish every two seconds when not waiting on
another operation. An older snapshot is marked stale, and controls are
disabled; a stale feed does not necessarily mean Codex has stopped.

## Cross-account setup (macOS only, after review)

Stop the running dispatcher before changing branches or configuration.
In the dedicated worker login, choose the main account's **short username**
(the output of `whoami` on the main login). Run the following once, with a
new directory name not previously used:

```sh
MAIN_USER='replace-with-main-short-username'
id "$MAIN_USER"
FEED=/Users/Shared/CodexDispatcherMonitor
umask 077
mkdir -m 700 "$FEED"     # must succeed; do not reuse an existing directory
chmod +a "user:$MAIN_USER allow list,search,readattr,readextattr,readsecurity" "$FEED"
chmod +a "user:$MAIN_USER allow read,readattr,readextattr,readsecurity,file_inherit,only_inherit" "$FEED"
ls -lde "$FEED"
```

Do not grant write, delete, broad group or everyone access. Do not change
permissions on the worker's home, private journal, or Codex configuration.
The separate directory has mode 0700, and each atomic feed file mode 0600.
The named inheritable macOS ACL is the intended cross-account read grant.
Verify those ACLs and mode on the actual generated file with `ls -le`.
If the main account cannot read the snapshot, stop and diagnose the ACL;
do not make the file or directory world-readable. ACL inheritance needs
live verification on the target macOS version.

Set these extra fields in the worker's ignored `config.local.json`:

```json
{
  "monitor_dir": "/Users/Shared/CodexDispatcherMonitor",
  "monitor_details": false
}
```

Merge the fields into the existing JSON, not a replacement configuration.
The directory must already exist. Default monitoring is off. Start the
broker normally and wait for its snapshot. If explicitly desired, set
`monitor_details: true` to include bounded Codex message and command text
excerpts. Such model-generated text may contain sensitive information; keep
it false unless both accounts are trusted and the task content is suitable.
Prompts, full tool outputs, reasoning, session IDs, tokens, raw diff contents,
and actual artifact bytes are deliberately not exported. File names and
checkout summary metadata may still be sensitive.

From the main login, check readability without printing the feed:

```sh
test -r /Users/Shared/CodexDispatcherMonitor/dashboard.json && echo readable
test ! -w /Users/Shared/CodexDispatcherMonitor/dashboard.json && echo read-only
test ! -w /Users/Shared/CodexDispatcherMonitor && echo directory-read-only
```

All three checks must pass. Clone/update the reviewed dispatcher source
under the main account (not the worker state). From that clone:

```sh
python3.12 -m dispatcher.dashboard \
  --feed-dir /Users/Shared/CodexDispatcherMonitor \
  --queue OWNER/PRIVATE-QUEUE --queue-id 12345
```

Open the private URL printed in the terminal. It binds a random port on
127.0.0.1 only and uses an unguessable URL path. Do not share the URL, forward
the port, or expose the service through a proxy. Keep the dashboard terminal
open and stop it with Ctrl-C. The worker can continue independently.

## Optional controls

To post commands, use an explicitly approved main-account GitHub credential
scoped to the **private control queue only** (Issues read/write, Metadata
read). Never reuse a target-write credential for the dashboard. Supply it
in a fresh shell as `GH_TOKEN` using a hidden prompt or secure store; it is
not placed in the feed or served to the browser. Add to the above command:

```sh
--control --owner-id 123456
```

The ID must be the allowed issue author/operator for the queue. The server
checks the unguessable URL and independent form token, rejects cross-site
requests, and verifies exact queue identity, private visibility, current GitHub user, active
snapshot and issue identity before posting only the approved commands.
Controls: request status, cancel (clears queued follow-ups), and resume
saved session or retry after interruption. Cancel is not a reversible process
suspension. The worker remains the only executor. The browser does not get
a GitHub token; the dashboard sends comments through the same GitHub
transport. No arbitrary shell, merge, deployment or checkpoint controls.

When the separately approved artifact relay is enabled, the dashboard can
request a SHA-256 for an eligible output and explicitly request export of
that exact hash. A verified transfer links to the private GitHub Actions
run; compare the hash and retrieve the artifact using the existing verified
procedure. The dashboard neither serves raw artifact bytes nor opens them.
If a command response is uncertain, inspect the issue before repeating it.

## Acceptance

In a disposable private queue, verify status/heartbeat on the main login
while the dedicated login runs in the background. Confirm changed-file
summary, reported tests, activity and optional excerpts; cancel a disposable
long turn, then resume explicitly. Test approved hash-pinned synthetic
artifact export only after the relay is enabled. Confirm stale/offline
display when the broker stops and that other local accounts cannot read
the feed. Verify the unguessable URL and host/origin checks, that the
read-only mode has no command controls, and that no broad ACL or tokens
were added to the worker account. Linux unit tests simulate the feed and
HTTP control, not real macOS ACL inheritance or browser smoke.
