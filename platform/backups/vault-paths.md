# Backups

Teams: [Using backups](../../docs/backups/using-backups.md). Design: [Backup design](../../docs/backups/design.md).

Cluster-wide values live in `platform/backups/settings.yaml` (`ConfigMap` `backup-settings`): S3 endpoint and region, backup and controller images, default schedule and mode, job resources, and the Vault mount and role. Moving this to another cluster means editing that file. The Azure container is the first path segment of each team's `sas_url`, so it is not a cluster setting.

A team file only names the team and its buckets. The controller fills the rest from `backup-settings`. Set a field on the team only when it differs.

```yaml
apiVersion: backup.lab.test/v1alpha1
kind: TeamBackup
metadata:
  name: analytics
  namespace: backups
spec:
  buckets:
    - name: warehouse
    - name: raw
```

Vault paths follow `<vaultMount>/teams/<team>/...` on the CLI and `<vaultMount>/data/teams/<team>/...` in the injector. With `vaultMount: secret` that is:

| What | CLI path | Injector path | Keys |
|---|---|---|---|
| Azure container SAS | `secret/teams/<team>/azure-blob` | `secret/data/teams/<team>/azure-blob` | `sas_url` |
| Bucket S3 keys | `secret/teams/<team>/s3/<bucket>` | `secret/data/teams/<team>/s3/<bucket>` | `access_key`, `secret_key` |

Override with `spec.azure.vaultPath` or `spec.buckets[].s3VaultPath` when a team does not use that layout. Values are stubs or real secrets in Vault. Do not put a SAS URL or S3 keys in git.

The Vault CLI path omits `/data/`. Example team `analytics`, buckets `warehouse` and `raw`:

```
secret/teams/analytics/azure-blob
secret/teams/analytics/s3/warehouse
secret/teams/analytics/s3/raw
```

`sas_url` needs a container SAS with read, write, list, and delete so an incremental sync can move replaced objects into `archive/<timestamp>/`.

Backup pods use the `backup-job` ServiceAccount in namespace `backups`. Vault Kubernetes auth role `backups` can read those two path shapes. The agent injector writes the keys to `/vault/secrets/` and does not leave them in a Kubernetes Secret or in git.

## Options

Azure layout, per bucket: `<container>/<team>/<bucket>/current/` and `archive/<YYYYMMDD_HHMMSS>/`. The container name is the first path segment of `sas_url`. Defaults are 4 transfers, 8 checkers, and 16M chunks. Each bucket has its own CronJob.

`TeamBackup.spec.mode`:

| Mode | Behavior |
|---|---|
| `incremental` (default) | `rclone sync` into `current/`. Replaced and deleted objects are moved to a new `archive/<YYYYMMDD_HHMMSS>/`. |
| `full` | `rclone copy` into `current/`. Objects already in `current/` are left in place. |

`RestoreRequest` starts one Job. `BACKUP_MODE=restore`.

| Field | Env | Behavior |
|---|---|---|
| `from` | `RESTORE_TIMESTAMP` | `latest` (default) copies `current/`. `YYYYMMDD_HHMMSS` copies that archive directory. Anything else is rejected. |
| `restoreTarget` | `RESTORE_TARGET` | `new-bucket` (default) or `overwrite`. |
| `confirm` | `CONFIRM` | Must be `true` when `restoreTarget` is `overwrite`. Overwrite is `rclone copy` into the original bucket, not `sync`, so objects already there are not deleted. |
| `restorePath` | `RESTORE_PATH` | Optional destination on the same S3 endpoint (`bucket` or `bucket/prefix`). Replaces the default. Omitted, `new-bucket` writes `<bucket>-restore-<timestamp>` (`timestamp` is `from`, or the UTC time of the restore when `from` is `latest`). Omitted, `overwrite` writes the original bucket. |

`restorePath` is rejected when it is empty, absolute, or contains `.` or `..` segments. It is also rejected when the destination bucket is the source bucket, unless `restoreTarget` is `overwrite` and `confirm` is `true`.

`BACKUP_MODE=list` runs `rclone lsd` on `archive/` so a timestamp can be chosen. It is an image mode, not a CR field.
