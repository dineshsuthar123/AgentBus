# Native installed upgrade and rollback drill

Use [the offline probe](../../scripts/terminal_upgrade.py) to exercise the move from a pre-terminal schema 7 release to the shell candidate on CPython 3.11 through 3.14. Keep the previous and current wheels in **separate directories**. The public beta version and filenames can match. Verify the SHA-256 digests against trusted release evidence before running either package. This probe compares its inputs to installed archive hashes reported by pip. It cannot authenticate an untrusted build.

For each interpreter, pre-stage its compatible dependency wheels under an approved, local directory. The following POSIX example uses a new directory per interpreter. On Windows substitute the corresponding Python launcher, such as `py -3.12`, for `python`. Downloading dependencies requires the approved package index or a mirror. Run the drill itself offline.

```sh
python -m pip download --only-binary=:all: --dest prior-inputs "$previous"
python -m pip download --only-binary=:all: --dest current-inputs "${candidate}[shell]"
mkdir dependencies
for file in prior-inputs/*.whl current-inputs/*.whl
do
  case "${file##*/}" in
    syndra-*) continue ;;
  esac
  cp -n "$file" dependencies/
done
python scripts/terminal_upgrade.py --previous "$previous" --candidate "$candidate" --wheelhouse dependencies --output upgrade.json
```

If the two Syndra wheels have the same name, direct pip to an empty staging directory for each download. Copy **only dependency wheels** into the shared wheelhouse. Supply both product wheels directly to the probe. The output path must be new. Retain each failed run with its interpreter, inputs and phase.

The probe creates an isolated user home and virtual environment with a space and Japanese characters in the path. It installs binary packages with the index disabled, runs pip consistency checks and validates that both Python packages load inside the environment. It checks the following transitions.

1. Seed an approved synthetic run with the previous package. Add a repository entry using the supported index v1 migration.
2. Force installation of the candidate with its shell extra. Check execution schema 8 and the latest index, both migration backups, run and repository identities, and migration idempotence. Verify that newer and corrupt state and index files are rejected without mutations. Run non-interactive shell discovery with UTF-8 mode explicitly off and on.
3. Restore both pre-upgrade SQLite backups to a separate recovery directory. Reinstall the previous wheel and read only that earlier pair. Confirm the absence of the shell module, the previous schema versions and the same run and repository identities. Uninstall and check for leftover package imports and command entry points.

This synthetic rollback isolates the **package** transition. It retains compatible dependency versions during the reversion and exercises neither external effects nor a production recovery. Keep an approved previous dependency set and use the [coordinated restore procedure](operations.md) for real data. Never open upgraded storage with an older binary. [Regression tests](../../tests/test_terminal_upgrade.py) also inject failing migration SQL and check the failed journal, original version and backup integrity.
