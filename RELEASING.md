# Releasing

## Version 0

Until Pax 1.0, the action is at version 0, like Pax. Its releases are immutable `v0.Y.Z` tags with no
moving `v0` tag, since any `v0.Y` may change an input; workflows pin a full commit SHA. Bump `Y` for a
change an existing workflow would notice, `Z` otherwise, and tag the same way as below, minus moving a
major tag. Don't list a `v0` release on the GitHub Marketplace.

## From `v1`

The action's `v1` ships together with Pax 1.0, once its inputs have settled. From then on, workflows
reference this action as `pydantic/pax-action@v1`, so a release is an immutable `vX.Y.Z` tag plus
moving the `v1` tag to it.

1. Merge to `main` and wait for CI, including the end-to-end jobs, to pass on the merge commit.
2. Tag the release and push it:

   ```sh
   git tag -s v1.2.3 -m v1.2.3
   git push origin v1.2.3
   ```

3. Move the major tag to it:

   ```sh
   git tag -f -s v1 v1.2.3 -m v1
   git push -f origin v1
   ```

4. Create a GitHub release from `v1.2.3`. The first release is the one that lists the action on the
   GitHub Marketplace: tick **Publish this Action to the GitHub Marketplace** in the release form.

## Updating the pinned version

`pax-version` defaults to an exact version, so each Pax release needs a change here to reach
workflows that use the default. Bump the default in `action.yml`, the Inputs table in `README.md`
and the `pydantic-ai-pax` pin in `pyproject.toml` together, and let CI install and run it. Pax pins
its own Harness and `pydantic-ai-slim`, so nothing else needs bumping. Before `v1`, a new default
version is a `v0.Y.Z` like any other change; after `v1`, it is released as a `v1.x.y`: it is not a
breaking change.

A change that would break an existing workflow — renaming or removing an input, changing a default
in a way a workflow would notice — is a `v2`, not a `v1.x`.
