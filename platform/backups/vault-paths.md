# Backup Vault paths

Values are stubs. Do not put a real SAS URL or S3 keys in git.

The cluster Vault is KV v2 at `secret/`. The Vault CLI path omits `/data/`. The Vault agent injector and the TeamBackup fields use the data path.

| What | CLI path | Injector / CR path | Keys |
|---|---|---|---|
| Azure container SAS | `secret/teams/<team>/azure-blob` | `secret/data/teams/<team>/azure-blob` | `sas_url` |
| Bucket S3 keys | `secret/teams/<team>/s3/<bucket>` | `secret/data/teams/<team>/s3/<bucket>` | `access_key`, `secret_key` |

Example team `analytics`, buckets `warehouse` and `raw`:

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
