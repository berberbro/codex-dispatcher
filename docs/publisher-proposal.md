# Isolated draft PR publisher

Implemented as an **inert template** for review, not installed or run. It
takes an exact task candidate from the Mac and opens a draft PR only after
a distinct authorized human approves that exact request remotely.

## Trust and roles

- **Mac / local Codex:** no target write credential. An authorized issue
  comment `/candidate <exact-40-hex-HEAD>` only works for a clean completed
  task on its designated branch with an unchanged checkout base. It sends
  bounded Git **object data** through the existing private relay and returns
  the exact request JSON on the issue. Existing export opt-in is required.
  The optional relay token writes the private *control repo* only, never a
  target. Do not grant the Mac a publication token.
- **Requester:** a separately configured GitHub identity may submit a
  candidate to the publisher using `workflow_dispatch` on the private queue's
  protected default branch. No target write access is needed. The preview
  job records the exact tuple: issue, target, designated branch, base, HEAD,
  transfer run/name and SHA-256. The publisher reads the original eligible
  private task directly and derives the expected branch from its issue
  number and ticket. A tag, fork, rerun attempt or other workflow cannot
  substitute for a new authorized dispatch.
- **Independent human reviewer:** verify the candidate and target ruleset,
  then approve the protected environment with the *exact comment* printed
  in the preview, `publish <tuple-digest>`. The code checks GitHub's Actions
  review history for the environment's numeric identity, separate eligible
  reviewer and exact digest, both before minting an App token and immediately
  before the publication stage. Requester and reviewer allowlists may not
  overlap. If the engineering manager shares the owner's GitHub identity,
  supply a distinct requester account. An unreviewed/unsupported environment
  does not fall back to automatic publication.
- **Hosted publisher:** after approval, obtain an expiring installation
  token from a dedicated GitHub App, narrowed to **one target repo**, only
  Contents write and Pull requests write (plus implicit Metadata read).
  The App private key is a secret of the protected Actions environment,
  not on the Mac or in any task. The pinned minting action revokes the
  token at teardown by default. No Administration, Workflows, Deployments,
  Actions write or environment access is granted to the target app.

## Independent protection and deployment prerequisites

1. Separately protect the private **control repo's default branch** and all
   modifications to its publisher code, workflow and policy. Restrict the
   control repo to trusted operators. Provision a `dispatcher-publish` Actions
   environment with required human reviewers, prevent self-review, restrict
   it to the default branch, and turn off administrator bypass. The
   environment is the approval gate, not a service deployment. If required
   reviews aren't offered for a private repo on your GitHub plan, stop.
2. In each **target** use GitHub-native rules, managed by a human
   administrator, not by the publisher:
   - Keep the existing PR-review and exact-head CI requirement. Ensure the
     base has active ruleset entries for at least one required approval and
     the pinned check name (e.g. `Regression tests`). The publisher never
     edits these and does not certify that candidate CI has passed.
   - A separate *active repository branch ruleset* must apply to exactly
     `refs/heads/<base>` and include **Restrict updates** with no automated
     merge/fetch exception. Only separately approved human maintainers may
     bypass this base-write guard. **Do not add the publisher App, a deploy
     key, or a broad role that can include automation to the bypass list.**
     Pin this ruleset's numeric ID in policy. The run verifies the active
     rule and live base; GitHub enforces it independently of publisher code.
     A least-privilege token cannot always read the bypass list. The
     independent human checks that list in GitHub before approval; do not
     grant Administration write just to inspect it.
   - Verify normal branch/PR CI is read-only, CPU-only and secretless on
     dispatcher branches; no deployment or checkpoint workflow runs on
     `dispatch/**`, on opening a draft, or on updating its branch. Disable
     push-triggered deployment paths that target arbitrary branches
     before installation. The publisher itself has no deploy, checkpoint,
     auto-merge, ready-for-review or merge operation.
3. After installation is separately approved, place the trusted
   `dispatcher/` module in the control repo's protected default branch
   together with [the workflow template](../examples/dispatcher-publish.yml)
   at `.github/workflows/dispatcher-publish.yml`. Copy
   [the policy example](../examples/publisher-policy.json) to
   `.github/dispatcher-publish-policy.json` there and replace all example
   IDs. Store the dedicated App ID as environment variable
   `DISPATCHER_PUBLISH_APP_ID` and its private key as protected environment
   secret `DISPATCHER_PUBLISH_APP_KEY`. Install that App only on approved
   targets; no target ruleset bypass. Keep the private relay workflow and
   authorization from the existing installation guide.
4. The authorized requester copies the full candidate JSON into the
   `request` input of **Dispatcher draft publisher** or runs the workflow
   remotely with `gh workflow run dispatcher-publish.yml -R OWNER/QUEUE
   --ref main -f request=...`. That credential needs access to dispatch on
   the queue only. GitHub connectors that don't expose workflow dispatch
   require this small remote UI/CLI step. The reviewer separately verifies
   the preview and enters its exact approval comment.

## Code and recovery constraints

Submitted objects are read in a new temporary **bare** Git repository with
a clean HOME, no worker configuration, filters, hooks, checkouts or
submodule fetches. Git transport has TLS, a fixed host, an exact source base
and destination ref, and does not force-push. The credential is not in the
environment of the object import, history, diff or integrity-check
subprocesses. The pack is size/hash checked, strict-imported and required
to form at most 50 linear commits anchored to the live exact base. Per-commit
checks refuse changes to normal target governance files, workflow settings,
Git attributes, symlinks and submodule entries. Source code and tests from
the submitted pack are never executed by the publisher. Normal target CI,
if any, runs separately under the already-existing target policy.

A differing target ref can only fast-forward to an approved descendant.
A closed, ready or wrong-base PR is left untouched. Conflicting refs and
a moved base fail closed. If GitHub accepted the push or draft creation but
its response was lost, start a **new dispatch and fresh approval for the
same tuple**. The publisher reconciles exact remote ref and draft before
creating anything; it never force-pushes, recreates a closed draft or
starts multiple drafts. Once verified it reports the draft PR URL and SHA
to the private issue, with duplicate-report reconciliation. As branch and
PR updates are not a single API transaction, don't concurrently promote,
close or mutate the task branch during a publish run. A partial write is
recoverable; it is never treated as successful until verification.

For the live smoke test, use disposable private control and target repos,
synthetic code and short-lived credentials. Verify wrong approval, moved
base, missing enforced guard and disallowed changes fail without a write.
Verify a valid candidate opens exactly one unmerged draft, then approve
the same tuple in a fresh workflow and confirm the same URL and HEAD.
Never test production merge, deployment or checkpoint promotion.
