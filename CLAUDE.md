# winix (fork): working notes for Claude

The owner's fork of the Winix Home Assistant integration, branch `bd` (upstream stays on `main`). Versions are
`<upstream>-bd.N`. Changes so far: presets (Auto before Sleep, PlasmaWave named only when on), an `airflow`
attribute, Auto always sent. Keep changes small and reviewable, so they could go upstream. Public repo: no personal
data. The C909 is cloud-only: Home Assistant polls Winix's cloud about every 5 min, and right after a command it can
briefly report the old state.

## Design principles
Shared by all of the owner's projects; one source, imported here:

@~/src/home-assistant/docs/design-principles.md
