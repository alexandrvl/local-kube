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
