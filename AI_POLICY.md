# AI Policy

This is a personal Home Assistant custom component. There are two active
contributors and limited time, so this policy is intentionally short. It
describes how we use AI, not a process we cannot keep.

## AI may write code

We do not have time or inclination to attempt to determine whether something
is written by a human or an AI. There is not a solid, practical way to be
sure about this either way. As such, AI tools, including coding assistants
and agents, may be used to write, edit, review, and document code.

We do not require AI use to be labeled in commits, pull requests, or comments.
The same quality bar applies whether a human or an AI wrote the change.

## The maintainer remains responsible

AI is a tool. The maintainer still owns the result.

- The person creating a pull request must understand a change well enough to
  explain it and be willing to resolve bugs it introduces.
- The maintainer reviews every change before it is merged.
- The maintainer tests on a real Home Assistant server before a new release
  is published. We would expect that if you create a pull request, you have
  actually tested it on a real Home Assistant server.

## Code quality

Code is expected to be concise and readable, and to match the surrounding
style.

- Prefer the smallest change that solves the problem.
- Follow existing linting and formatting (ruff, mypy, pre-commit).
- Keep comments and docstrings only where they add information the code does
  not already make obvious.
- Do not add unused abstractions, extra files, restated comments, or unrelated
  refactors.
- Do not commit secrets, credentials, or copied code you do not have the right
  to contribute.

Changes that are large, generic, or hard to follow will be asked to be slimmed
down or rewritten.

## What this policy does not do

We do not ban autonomous agents, require disclosure of how a change was
written, or run a separate review workflow. For a project this size, the
practical controls are maintainer review, testing on a real Home Assistant
server before release, and a preference for small, readable diffs.
