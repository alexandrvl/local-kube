# Backup design

Teams keep objects in Seaweed S3. Those objects need a copy outside the cluster, and a way to put one bucket back without writing over the others. The GitOps app `platform/backups/` is that copy.

## Problem

A shared backup job would mix teams and buckets, and a restore of "the team" would be the wrong unit. The unit is one bucket. Credentials stay in Vault. Moving the same design to another cluster should mean editing one settings file, not every team manifest.

## Components

The controller is a small Python reconciler in namespace `backups`. It watches `TeamBackup` and `RestoreRequest` (`backup.lab.test/v1alpha1`). For each bucket on a team it keeps one CronJob. For each restore request it starts one Job. Buckets do not share a pod.

The job image runs rclone. Source is S3 (Seaweed, provider Minio). Destination is Azure Blob, authenticated with the team's container SAS. Defaults are 4 transfers, 8 checkers, and 16 MiB chunks.

The Vault agent injector runs before the job, as ServiceAccount `backup-job` and role `backups`, and exits when the files are written (`agent-pre-populate-only`). The job reads `/vault/secrets/` and does not receive the values as environment variables that would show up in the pod spec. Nothing secret is stored in a Kubernetes Secret or in git.

Seaweed S3 is the source endpoint. Azure Blob is the durable copy. The container name is taken from the SAS URL, not from cluster config.

## Backup modes

`incremental` is the default. rclone syncs the bucket to `<container>/<team>/<bucket>/current/`. Objects that this sync replaces or deletes are moved under `archive/<YYYYMMDD_HHMMSS>/` (UTC).

`full` copies into `current/` and leaves objects already there in place. It does not write an archive timestamp.

`list` is an image mode, not a custom-resource field. It runs `rclone lsd` on that bucket's `archive/` so a timestamp can be chosen.

Each mode is one bucket. The analytics example is two CronJobs, `warehouse` and `raw`, not one job for the team.

## Restore safety

A `RestoreRequest` has a single `bucket` string. Restoring `raw` does not read or write `warehouse`.

`new-bucket` is the default. The copy lands in a new bucket on the same endpoint: `<bucket>-restore-<timestamp>` when `restorePath` is omitted, or the bucket (and optional prefix) named by `restorePath`. `latest` reads `current/`. A `YYYYMMDD_HHMMSS` value reads that archive directory. Any other `from` is rejected.

`overwrite` is explicit. It requires `confirm: true` and uses `rclone copy` into the original bucket, not `sync`, so objects that exist only in the live bucket are left there. A `restorePath` whose first segment is the source bucket is rejected unless that overwrite was confirmed. Empty paths, absolute paths, and `.` or `..` segments are rejected.

## One place for cluster settings

`platform/backups/settings.yaml` is the ConfigMap `backup-settings`: S3 endpoint and region, backup and controller images, default schedule and mode, job CPU and memory, Vault mount, and Vault role. The controller fills any field a team omits. A team manifest is the team name plus the bucket list. A team sets `schedule`, `s3Endpoint`, `azure.vaultPath`, or `s3VaultPath` only when it must differ from the convention `<vaultMount>/data/teams/<team>/azure-blob` and `<vaultMount>/data/teams/<team>/s3/<bucket>`.

Taking this to another cluster is an edit to that file (and the Vault policy and network policy that name this cluster's Vault and Seaweed). It is not an edit to every team.

## Volume cap

Seaweed's volume server will not create a volume past `maxVolumeCounts` on the Seaweed CR (`platform/seaweedfs/manifests/seaweed.yaml`). Each S3 bucket is its own collection. The first object in a bucket, including the first object of a restore into a new bucket, needs a free slot. When no slot is free, the put fails with no writable volumes.

On this lab the cap started at 8 and was already full after the analytics buckets had been written. Each new restore destination needed one more slot, so the cap was raised with the GitOps CR and the volume pod restarted with the new limit. A restore does not delete source objects to free space. The cap has to be large enough for the source buckets and for every new destination bucket still in use.
