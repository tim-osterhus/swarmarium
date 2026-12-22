# Experimental SpacetimeDB backend

This optional backend exposes a transactional command path and a native event subscription. Use [SQLite](../docs/quickstart.md) for the supported onboarding flow. The module has separate provisioning. Updating the Python gateway alone cannot change a deployed module.

## Regenerate and build

Start with the source root. Install the SpacetimeDB 2.17.0 CLI separately and use Node satisfying the pinned SDK's engine requirement (`^22.23.4 || ^24.22.1 || >=26.12.1`) with npm. In the example, `spacetimedb-cli` refers to that exact executable. Use an isolated CLI home, verify its version and keep credentials outside the source.

```sh
npm ci --prefix spacetime/module --ignore-scripts
npm ci --prefix spacetime/client --ignore-scripts
npm --prefix spacetime/module run typecheck
spacetimedb-cli generate --lang typescript --import-extension js --module-path ./spacetime/module --out-dir ./spacetime/client/src/module_bindings --no-config --yes
npm --prefix spacetime/client run typecheck
npm --prefix spacetime/client run build
```

Generate locally from the module before building the client. The generated directory is ignored. Use a clean source tree for regeneration. Confirm that the expected `my_events` view and gateway procedure are present and that no private tables are exposed as queryable tables in `index.ts`. Type definitions alone do not confer read access. Keep build products out of source control. These commands require no live database.

## Verification limits

A passing build verifies the interface and compilation. To test live behavior separately use a disposable engine and an isolated namespace. In a development checkout, set `SWARMARIUM_STDB_BIN_DIR` to the directory of the pinned CLI and standalone binaries. The opt-out `SWARMARIUM_TEST_STDB=0` skips live tests. See [client usage](client/USAGE.md) and [measured delivery paths](../docs/case-studies/event-visibility.md).
