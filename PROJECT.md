# unumS22linux (unums22linux / project-22ff1b024581)

## Goal

Native Linux boot and Rust touch, voice, camera, and UI bridge on Samsung Galaxy S22 without Android underneath.

## Current State

Active; 3 of 5 mapped skills locally verified.

## Repo

- `corpunum/unumS22linux`

## Skills to Use

- `fleet-devices`
- `device-compute`
- `rig-doctor`
- `git-worktree-hygiene-audit`
- `worktree-dev`

## Open Tasks

- Verify read-only compute inventory locally.
- Build S22 Linux health and package drift check skill.
- Stabilize CI workflow.
- Keep hardware-facing probes read-only until a device check passes.

## Limits

Do not commit device keys or personal credentials; device branches live in dedicated private repos; detached worktree and unumship for changes. Prefer read-only checks before any device-facing change. Record boot, touch, voice, camera, and UI bridge acceptance checks before starting device-facing work.
