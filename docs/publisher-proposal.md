# Draft publisher proposal (not enabled)

The current broker discovers and reports exact-head PR URLs; it does not push
or open target PRs. A second environment is required before giving the
dispatcher target-write authority. A token outside the Codex child's env is not
sufficient if the two processes share the same account, filesystem and process
namespace. Do not put a push credential on the Mac.

Recommended design: separate, GitHub-hosted publisher in the protected
private control repo. The publisher takes an approved transfer reference and
an authorization tuple (queue repo ID, task ID, target repo ID, assigned
branch, expected base, candidate HEAD and bundle SHA-256). The approver must
be a human distinct from any programmable manager credential; if the manager
acts as the founder's GitHub user, require a separate human-approved workflow
environment. The approver approves the exact tuple, not an open-ended session.

After approval, the hosted job verifies the immutable artifact and the
expected Git objects in a fresh isolated repository: no worker Git config,
checkout, hooks, filters, submodule commands, scripts or tests execute.
Input is bounded Git object data, never a workspace. Only an expected
fast-forward update of the assigned `dispatch/<issue>-<ticket>` branch is
eligible. Reject a moved base/ref or a candidate mismatch; don't force-push.
Dirty work is reported, not automatically staged. A first version should
only publish a candidate already committed in the worker clone and approved
by its exact HEAD.

Once validated, a short-lived GitHub App token scoped to the single target
can update the exact review branch and create or find its **draft** PR. Target
branch rules must deny the App merges or main updates, with no bypass;
GitHub's Contents write permission alone does **not** limit a token to a
single branch. Do not grant deployments, environments, runner settings,
workflows, administration, secrets or checkpoint-release permissions.
Reconcile by branch/head/base and draft state before retrying publication,
and report the verified PR URL and SHA to the private queue. Do not enable
auto-merge or use a real target for initial smoke testing.

Before installation: verify exact-head authorization, fresh human approval,
no target write credential on the Mac, closed/head-drift failure, no changes to
a protected branch, no execution from the bundle, reliable retries without
duplicate PRs, and an unmerged draft in a disposable private repository.
