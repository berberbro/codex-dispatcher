# Codex Dispatcher

Read README.md, docs/architecture.md, docs/install-macos.md and the tests
before changing the task protocol or transport. Keep examples generic; never
commit credentials, real task bodies, private repository metadata or datasets.

- Use private, identity-pinned queue and target repositories; do not accept
  prompts from unapproved accounts, PRs, issue titles, edited follow-ups or
  text attached to a GitHub event. Keep shell arguments separate from prompts.
- Run exactly one local Codex turn at a time, with local ChatGPT authentication,
  sandboxing, no automatic approval escalation, and no GitHub credentials in its
  subprocess environment. Do not add arbitrary shell execution or a webhook.
- Do not weaken target AGENTS.md or branch protection. Founder approval is
  required before any merge, paid compute, promotion, deployment, material
  architecture change or real payout. The broker never performs those actions.
- Treat handles, test claims and audit summaries as untrusted until verified.
  Report reproducible evidence, exact commits and limitations. Keep tickets on
  review branches and run `python3 -m unittest discover -s tests -v`.
- Do not install or start a workflow, runner, launch agent or dispatcher merely
  to review a patch. Live smoke tests require a disposable approved private queue.
