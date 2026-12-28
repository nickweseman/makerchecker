<!--
Maker-Checker Pull Request Template
- Branch naming: `mc/issue-<n>` (rebased onto the repo's default branch).
- Runner owns all state label flips (`needs-maker` / `needs-checker` / `needs-nick` / `approved`); agents never flip labels.
- Map EVERY acceptance criterion ID (A1, A2, ...) from the linked issue to concrete proof below.
-->

Closes #<issue-number>

## Summary

<!-- Brief summary of what changed and why. -->

## Acceptance Criteria Evidence Bundle

| Criterion | Requirement | Implementation (files / symbols) | Proof (test, command output, log, or screenshot) |
|---|---|---|---|
| **A1** | | | |
| **A2** | | | |
| **A3** | | | |

## Verification Run

```text
# Exact test / lint / format commands run and their results
```

## Maker Checklist

- [ ] Rebased cleanly onto the repository's default branch before opening/updating this PR
- [ ] Did not edit the issue spec or acceptance criteria
- [ ] No unrelated files or formatting churn outside scope
- [ ] Data / export / sync integrity preserved (if applicable)

## Notes / Deviations

<!-- Minor implementation decisions settled within scope, or "None". -->
