# Shared-block ownership evidence

## Scope

This is a research note for qualification, not an operational procedure or a
claim that historical ownership can be established. The reviewed source is
`b494a8947f6febe6c12481493bc51a465814b670`.

## Source observations

- `zstacklib/zstacklib/utils/sanlock.py`: the `Resource` parser represents the
  observed lease record; `HostsState` represents the observed host status.
- `zstacklib/zstacklib/utils/lvm.py`: `get_other_exclusive_owner` reports
  observed exclusive ownership or an inconclusive result. It does not expose
  a complete history of ownership transitions.
- Neither observation, by itself, establishes the absence of an ownership
  change during an interval for which evidence is unavailable.

## Qualification requirements

Before any historical ownership evidence is used for automatic recovery,
establish the semantics of the deployed sanlock build, including any
distribution or vendor modifications. Do not equate the behaviour of an
unrelated upstream version with that of the installed binary.

Evidence must be associated with the exact storage resource, ownership
identity and observation interval. Establish the provenance and freshness of
each observation, the conditions under which it is retained, whether the
history is complete, and how an unavailable or inconsistent report is
represented. Missing or ambiguous evidence must remain inconclusive.

A qualification fixture should distinguish an observed current owner from a
complete historical record, exercise missing and inconsistent observations,
and verify that incomplete evidence cannot be classified as historical proof.
Use isolated disposable fixtures and read-only observation. No production
storage changes are required for parser qualification.

## Decision

Historical ownership evidence is not qualified. Keep it separate from
current lease observations, watchdog readiness and host stop proof. Do not
change recovery policy on the basis of this note.
