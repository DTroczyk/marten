# 10. No secrets for host scripts in v1

Date: 2026-12-17

## Status

Accepted

## Context

ADR 0004 decided that secrets are not sent to the host in v1: a host run gets only `RUN_ID`, `RUN_TRIGGER` and the `PARAM_*` variables, prepended to the remote command. Sending secrets the same way would put them in the remote command line, where other users on the host can read them (`ps`, `/proc`); a safe transport (for example over the SSH session's standard input or `SendEnv`) needs more design than v1 can carry.

The manifest still accepted a `secrets` list on a host script. Such a script validated, its secrets were read, required and used for masking at run start, and then the script ran without them, with no hint to the owner (issue #84).

Rejecting the combination changes what the public `script.yaml` format accepts, which needs an ADR (CLAUDE.md). No field, name or meaning changes, and no manifest that worked before stops working: the rejected manifests never delivered their secrets.

## Decision

In v1, a script whose `run.target` is a host may not list secrets. Manifest validation rejects a non-empty `secrets` list on such a script with an error at `secrets` that says host scripts get no secrets and suggests removing the list or running the script locally. An empty list (`secrets: []`) and an omitted one are both valid. The script is listed with the error and cannot be run, like any other invalid manifest (spec §4).

A warning in the script list was considered and rejected: a script that runs without the secrets it declares fails in confusing ways, and an error is consistent with how every other manifest problem is reported.

## Consequences

- The owner learns about the limitation when the script is loaded, not from a failing run.
- The JSON Schema cannot express a rule across `run.target` and `secrets`; editors using `docs/script-manifest.schema.json` do not flag the combination, only the app does. The field description says the list is for local scripts.
- When a safe way to pass secrets to hosts exists, the rule is removed in the same change, so host scripts can list secrets again without any other format change.
