# Project configuration migrations

`update-infra.sh --dry-run` shows pending migrations and their configuration
diffs. A normal update applies them with the managed files, then records the
checkpoint in `.infra/bootstrap-migrations.json`. Commit the checkpoint with
the associated configuration changes.

If a write is interrupted, run `update-infra.sh` again to resume it. The
temporary `.infra/bootstrap-transaction.json` contains before and after
images for local recovery. Keep it out of commits. If a file has since changed,
the updater reports its path and leaves the record and the file intact. To
resume, compare the edit with the intended migration and restore the affected
file to its recorded before or after state, saving your later edits separately.
The updater never executes a project's retired hook.

If the hook migration reports a project-owned check, move that check to a
supported CI task or a project-owned workflow step. Then remove the retired
task and `[local].hook` setting before retrying. A custom hook script is left
for the project to manage.

## Adding a migration

Append a JSON file to the list in `manifest.json` with the next four-digit
number and a descriptive name. Keep published entries in order. A correction
gets its own entry. Fresh installs use the current templates and start at the
end of the migration list.

Each migration contains an `operations` array. Operations have a `kind` and a
project-relative `path` under `.infra/`:

| Kind | Rule |
| --- | --- |
| `create-file` | Supply UTF-8 `content` and optionally `executable`. An existing file must match. |
| `delete-file` | Require an unchanged managed file or supply the expected `sha256` and `executable`. A missing file is already migrated. |
| `toml-remove-array-value` | Supply a TOML `key` path as an array of segments and the string `value` to remove. |
| `toml-remove-key` | Supply a TOML `key` path and its expected `equals` value. An absent key is already migrated. |
| `retire-project-hook` | Reserved for migration 0001. Checks the old hook before editing CI configuration. |

Use the regular manifest to install and retire managed files. Add a migration
when an existing project needs a targeted edit, and keep the fresh-install
templates compatible in the same release. Verify the migration before
publishing an incompatible CI runner because existing projects may resolve
the runner from `main` before they run an infrastructure update.
