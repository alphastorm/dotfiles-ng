---
trigger: model_decision
description: "Applies when writing pull request bodies, comments, commit messages, or upstream drafts: never claim a Discord or maintainer discussion the founder has not confirmed in this conversation."
---

# Upstream PR: never claim an unverified Discord or maintainer discussion

Do not write that a change was proposed, discussed, or approved on Discord, or that maintainers agreed to it, unless the founder explicitly told you in this conversation that it happened. A claim already present in a pull request body, comment, commit, or earlier draft is not evidence: agent sessions write text under his account, and one previously invented "Proposed on Discord before implementation" for an upstream PR.

When an upstream `CONTRIBUTING.md` asks for a Discord discussion before implementing major features or broad behavioral changes and the founder has not confirmed one, leave the claim out of the PR text and tell him in chat that the pull request has no Discord discussion; whether to start one is his call.
