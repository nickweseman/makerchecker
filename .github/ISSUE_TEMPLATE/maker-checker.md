---
name: Maker-Checker Feature / Task
about: Spec + testable acceptance criteria for the maker-checker agent loop
title: "[MC] "
labels: needs-maker
assignees: ''
---

<!--
Maker-Checker Issue Template
- Intake goes straight to `needs-maker` (relabel `needs-nick` to pause/stop).
- Only Muse or Nick may apply the `fast-lane` label (mechanical/low-risk changes that skip the checker).
- Maker must NOT edit this spec or its acceptance criteria.
- Size labels: `size:S`, `size:M`, `size:L`.
-->

## Goal / Mini-Spec

<!-- Clear, concise description of the user-facing behavior or change to build. -->

## Scope & Non-Goals

- **In scope:**
- **Out of scope:**

## Size & Lane

- **Size:** `S` | `M` | `L`
- **Lane:** `standard` (maker -> checker -> auto-merge) | `fast-lane` (maker -> tests pass -> auto-merge; mechanical/low-risk only)
- **Deliverable:** `web / service` | `downloadable artifact (IPA/APK/binary)` (for artifact deliverables, build + artifact + inspection is the delivery gate; simulator/UI/unit test failures are reported as known limits unless this issue explicitly says tests gate)

## Acceptance Criteria

<!--
Binary, independently verifiable criteria written before implementation.
Use stable IDs (A1, A2, ...). Every criterion must be mapped to proof in the PR evidence bundle.
-->

- [ ] **A1:**
- [ ] **A2:**
- [ ] **A3:**

## Verification & Safety Checks

- **Test command(s):** <!-- e.g. `npm test`, `npm run format:check` -->
- **Data / compatibility constraints:** <!-- e.g. for Lift Log: sync/export JSON format unchanged unless explicitly specified above -->

## Context & References

- **Duplicate check:** Confirmed no existing feature/issue covers this.
- **Relevant files / docs:** <!-- pointers to SPEC.md, DECISIONS.md, or existing code -->
