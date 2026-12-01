# Using backups

Backups copy each team's Seaweed S3 buckets to Azure Blob. A restore copies one bucket back. Cluster defaults (endpoint, schedule, images, resources, Vault mount and role) live in `platform/backups/settings.yaml`. A team file does not repeat them.

## Add a team

Put one `TeamBackup` in `platform/backups/`. The name is the team. List the buckets. Nothing else is required.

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

The controller creates one CronJob per bucket. The default schedule and mode come from `backup-settings` (`0 2 * * *`, `incremental`). Set `schedule`, `mode`, `s3Endpoint`, or `resources` on the team only when that team must differ.

## Vault keys

Do not put a SAS URL or S3 keys in git. With `vaultMount: secret`, create these in Vault before the first run:

| What | CLI path | Keys |
|---|---|---|
| Azure container SAS | `secret/teams/<team>/azure-blob` | `sas_url` |
| Bucket credentials | `secret/teams/<team>/s3/<bucket>` | `access_key`, `secret_key` |

`sas_url` needs read, write, list, and delete on the container. The container name is the first path segment of that URL. Objects land at `<container>/<team>/<bucket>/current/` and, for an incremental run, replaced or deleted objects land at `<container>/<team>/<bucket>/archive/<YYYYMMDD_HHMMSS>/`.

Set `spec.azure.vaultPath` or `spec.buckets[].s3VaultPath` only when a team does not use those paths. Those fields are the KV v2 data path (`secret/data/...`).

## Restore one bucket

A `RestoreRequest` names one team and one bucket. It does not accept a list. `from` is `latest` (the `current/` copy) or an archive timestamp `YYYYMMDD_HHMMSS`.

```yaml
apiVersion: backup.lab.test/v1alpha1
kind: RestoreRequest
metadata:
  name: analytics-raw-latest
  namespace: backups
spec:
  team: analytics
  bucket: raw
  from: latest
  restoreTarget: new-bucket
  restorePath: raw-restored
```

`restoreTarget: new-bucket` is the default. Omit `restorePath` and the copy goes to `<bucket>-restore-<timestamp>` on the same S3 endpoint. Set `restorePath` to choose the bucket, or `bucket/prefix`.

`restoreTarget: overwrite` writes into the original bucket with `rclone copy`, which does not delete objects already there. It is rejected unless `confirm: true`.

To see archive timestamps before choosing `from`, the image can run `BACKUP_MODE=list` (`rclone lsd` on `archive/`). That mode is not a field on the request.

## Do not

- Put a SAS URL, access key, or secret key in a manifest or in git.
- Send one request that lists several buckets. Create one `RestoreRequest` per bucket.
- Set `restorePath` to the source bucket, or to a path whose first segment is the source bucket, unless `restoreTarget` is `overwrite` and `confirm` is `true`.
- Use an empty `restorePath`, an absolute path, or a path that contains `.` or `..`.
- Expect `overwrite` to remove objects that exist only in the live bucket. It copies; it does not sync.
