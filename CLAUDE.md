# winix (fork): working notes for Claude

The owner's fork of the Winix Home Assistant integration, branch `bd` (upstream stays on `main`). Versions are
`<upstream>-bd.N`. Changes so far: presets (Auto before Sleep, PlasmaWave named only when on), an `airflow`
attribute, Auto always sent; bd.5 ("step 0" of the owner's air-control executor design): `winix.set_state` (forced,
not optimistic, returns `{ok, steps, error}`), a per-device command lock, 10 s per-request timeouts, no cache guards
on fan actions (kept on the legacy `winix.plasmawave_*` services), no forced refreshes, debounced per-device
availability; bd.6: command trace (per-device ring, `winix_command_trace` event per command window, diagnostics) and the
fan's `state_source` / `reports_since_command` attributes (the report time `reported_at` is in diagnostics only: as an
attribute it would add a recorder row per report); bd.6-beta.2: a constant `integration_version` fan attribute and `v`
(the same version, read once from the manifest via `async_get_integration`) in every trace event and in diagnostics; bd.6-beta.3 (issue #30 traces): 2 s wait between
the switch to Manual and the speed (from Auto/Sleep), verify the speed at the first fresh report within 60 s (`VERIFY_WINDOW_S`) and resend it once (outcome recorded in the trace),
stale reports (made before the last request) don't overwrite an optimistic state, fresh reports counted from the last
request's start; bd.7 (issue #35): a per-device command state machine (`command_state.py`, pure `step()`; the wrapper
feeds it events and carries out its actions): speed and Auto commands verified, `confirmed` / `changed` (wrong
report made > 10 s after the request) / `not_applied` / `no_report` / `sent` / `failed`, one resend, an extra poll
5 s after a verified command, fan attributes `command_state` / `command_outcome` / `command_id`; a PlasmaWave-only
command no longer supersedes a verify. Tests: transition table, Hypothesis state machines (`hypothesis` in the test
image), replays of scrubbed real traces (`tests/fixtures/traces.json`: neutral names, relative times) (`trace.py`, `diagnostics.py`). Tests: `scripts/test.sh` (Docker; plain `pytest` inside, settings in `pyproject.toml`); the fake
Winix cloud is `tests/fake_cloud.py`. Keep changes small and reviewable, so they could go upstream. Public repo: no personal
data.
Enforced by the personal-data guard: `.githooks/` pre-commit and pre-push (once per clone: `git config core.hooksPath .githooks`) and `scripts/check-private.sh --all` in the tests; the denylist lives only in the private home-assistant repo. Never commit or push with `--no-verify`.
The C909 is cloud-only: Home Assistant polls Winix's cloud about every 5 min, and right after a command it can
briefly report the old state.

## Design principles
Shared by all of the owner's projects; one source, imported here:

@../home-assistant/docs/design-principles.md
