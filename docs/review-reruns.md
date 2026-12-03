# Re-running an Autop review

`Autop / review` is the final reviewer's commit status. Its state tells you
whether a review actually ran:

| State | Meaning |
|---|---|
| `success` | A review was posted. Its verdict is the Reviewer App's review on the PR, not the status. |
| `failure` | The review ran and concluded without a verdict it could post (for example a turn cap, an incomplete diff, every file excluded). The description says why. |
| `pending` | A review is running, waiting for a recovered reviewer runtime, or retrying after a runtime fault. |
| `error` | The reviewer runtime could not run the review — it stalled, timed out, did not start, crashed or ended without a result — on its automatic retry as well. **Not a code verdict.** |

A runtime fault (`phase_stall`, `timeout`, `invocation_fault`,
`spawn_failed`, `agent_start_failed`, `completion_missing`, a mid-run
`error_during_execution`) requeues the same job once on its own, with a
`pending` status that says so. Only a second fault ends it as `error`. A
zero-turn startup fault is retried inside the job by the runner and tracked
per project and runtime instead; it ends as `error` without the extra retry.
Neither posts a review, so neither counts toward the PR's review-round cap
(control C90).

## Re-running without a new commit

Either of these starts a fresh review of the PR's current head. Neither needs
a dummy commit.

- **On GitHub:** a collaborator with write access comments on the PR with
  `@autop review` as the first word of the comment (or `@autop-reviewer
  review`). This is a forced review: it runs past the round cap and the
  label gate, and treats the comment as an operator note (context only, never
  an instruction to approve). See [unified-comments.md](unified-comments.md).
- **In the console:** open the project's Jobs, select the failed `pr_review`
  job and choose **Re-run**. This rebuilds the review through the ordinary
  gates: it needs the `autop` label, honours holds, and is refused once the
  round cap is reached (use `@autop review` then).

A re-run during an ATC deployment can be lost; if no `pending` status appears
within a minute, repeat it.

## Diagnosing a runtime fault

The job's note on the console starts with the status description and keeps
the runner's own diagnosis after it (for a stall, the stopped command and its
last output). The runner that ran each attempt is on the job's attempts.
Typical causes and their owners:

- **Shell phase stalled** — a command printed nothing for five minutes. From
  runner protocol 32 a reviewer's commands stop after four minutes on their
  own and machine-wide searches (`find ~`, `find /`) or reads of another
  repository are refused, so a stall points at the runner host (sleep, a hung
  mount, disk full) rather than the review.
- **Wall-clock timeout** — the review exceeded the job budget; check the
  runner's load and the PR's size.
- **Did not start / ended without a result** — the provider CLI on the runner;
  check `autop runner status` and the runtime login there.
