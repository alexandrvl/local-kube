#!/usr/bin/env python3
"""Reconcile TeamBackup and RestoreRequest objects into isolated Jobs.

One CronJob per bucket. A RestoreRequest becomes one Job. Secrets stay in
Vault; the job pods only receive them through the Vault agent injector.
"""

import hashlib
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request

TIMESTAMP_RE = re.compile(r"^\d{8}_\d{6}$")
BUCKET_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

API = "https://kubernetes.default.svc"
CA = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"
NS_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
GROUP = "backup.lab.test/v1alpha1"
SETTINGS = "backup-settings"
INTERVAL = int(os.environ.get("RESYNC_SECONDS", "15"))
REQUIRED_SETTINGS = (
    "s3Endpoint",
    "schedule",
    "backupImage",
    "controllerImage",
    "vaultRole",
    "cpuRequest",
    "memoryRequest",
    "cpuLimit",
    "memoryLimit",
)
CTX = None


def log(message):
    print(message, flush=True)


def read(path):
    with open(path) as handle:
        return handle.read().strip()


def context():
    global CTX
    if CTX is None:
        CTX = ssl.create_default_context(cafile=CA)
    return CTX


def kube(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(API + path, data=data, method=method)
    request.add_header("Authorization", "Bearer " + read(TOKEN))
    request.add_header("Accept", "application/json")
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, context=context(), timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode()[:500]
        return exc.code, detail


def namespace():
    return os.environ.get("NAMESPACE") or read(NS_FILE)


def items(kind):
    plural = "teambackups" if kind == "TeamBackup" else "restorerequests"
    status, body = kube("GET", f"/apis/{GROUP}/namespaces/{namespace()}/{plural}")
    if status != 200:
        raise RuntimeError(f"list {plural} failed: {status} {body}")
    return body.get("items", [])


def owner(obj):
    return {
        "apiVersion": obj["apiVersion"],
        "kind": obj["kind"],
        "name": obj["metadata"]["name"],
        "uid": obj["metadata"]["uid"],
        "controller": True,
        "blockOwnerDeletion": True,
    }


def vault_data_path(mount, *parts):
    """KV v2 data path. mount is the Vault mount, usually secret."""
    root = (mount or "secret").strip("/")
    return "/".join([root, "data", *parts])


def load_settings():
    status, body = kube("GET", f"/api/v1/namespaces/{namespace()}/configmaps/{SETTINGS}")
    if status != 200:
        raise RuntimeError(f"configmap {SETTINGS} failed: {status} {body}")
    data = body.get("data") or {}
    missing = [key for key in REQUIRED_SETTINGS if not str(data.get(key) or "").strip()]
    if missing:
        raise RuntimeError("backup-settings missing " + ", ".join(missing))
    return data


def effective_spec(team_obj, settings):
    """Fill cluster defaults. A value on the team wins. Vault paths follow the convention."""
    spec = json.loads(json.dumps(team_obj.get("spec") or {}))
    team = team_obj["metadata"]["name"]
    mount = settings.get("vaultMount") or "secret"
    spec["schedule"] = spec.get("schedule") or settings["schedule"]
    spec["mode"] = spec.get("mode") or settings.get("mode") or "incremental"
    spec["s3Endpoint"] = spec.get("s3Endpoint") or settings["s3Endpoint"]
    spec["s3Region"] = spec.get("s3Region") or settings.get("s3Region") or "us-east-1"
    azure = spec.get("azure") or {}
    azure["vaultPath"] = azure.get("vaultPath") or vault_data_path(mount, "teams", team, "azure-blob")
    spec["azure"] = azure
    resources = spec.get("resources") or {}
    requests = dict(resources.get("requests") or {})
    limits = dict(resources.get("limits") or {})
    requests["cpu"] = requests.get("cpu") or settings["cpuRequest"]
    requests["memory"] = requests.get("memory") or settings["memoryRequest"]
    limits["cpu"] = limits.get("cpu") or settings["cpuLimit"]
    limits["memory"] = limits.get("memory") or settings["memoryLimit"]
    spec["resources"] = {"requests": requests, "limits": limits}
    buckets = []
    for bucket in spec.get("buckets") or []:
        item = dict(bucket)
        item["s3VaultPath"] = item.get("s3VaultPath") or vault_data_path(mount, "teams", team, "s3", item["name"])
        buckets.append(item)
    spec["buckets"] = buckets
    spec["backupImage"] = settings["backupImage"]
    spec["vaultRole"] = settings["vaultRole"]
    return spec


def resources_of(spec):
    resources = spec.get("resources") or {}
    return {
        "requests": {
            "cpu": (resources.get("requests") or {}).get("cpu", "10m"),
            "memory": (resources.get("requests") or {}).get("memory", "64Mi"),
        },
        "limits": {
            "cpu": (resources.get("limits") or {}).get("cpu", "200m"),
            "memory": (resources.get("limits") or {}).get("memory", "256Mi"),
        },
    }


def vault_template(path, key):
    return (
        '{{- with secret "' + path + '" -}}\n'
        "{{ .Data.data." + key + " }}\n"
        "{{- end }}"
    )


def pod_template(team, spec, bucket, mode, extra_env):
    azure = spec["azure"]["vaultPath"]
    s3_path = bucket["s3VaultPath"]
    labels = {
        "app.kubernetes.io/name": "s3-backup",
        "backup.lab.test/team": team,
        "backup.lab.test/bucket": bucket["name"],
    }
    env = [
        {"name": "S3_ENDPOINT", "value": spec["s3Endpoint"]},
        {"name": "S3_BUCKET", "value": bucket["name"]},
        {"name": "TEAM", "value": team},
        {"name": "BACKUP_MODE", "value": mode},
        {"name": "S3_REGION", "value": spec.get("s3Region", "us-east-1")},
    ]
    env.extend(extra_env)
    return {
        "metadata": {
            "labels": labels,
            "annotations": {
                "vault.hashicorp.com/agent-inject": "true",
                "vault.hashicorp.com/agent-pre-populate-only": "true",
                "vault.hashicorp.com/role": spec["vaultRole"],
                "vault.hashicorp.com/agent-inject-secret-azure": azure,
                "vault.hashicorp.com/agent-inject-perms-azure": "0644",
                "vault.hashicorp.com/agent-inject-template-azure": vault_template(azure, "sas_url"),
                "vault.hashicorp.com/agent-inject-secret-access-key": s3_path,
                "vault.hashicorp.com/agent-inject-perms-access-key": "0644",
                "vault.hashicorp.com/agent-inject-template-access-key": vault_template(s3_path, "access_key"),
                "vault.hashicorp.com/agent-inject-secret-secret-key": s3_path,
                "vault.hashicorp.com/agent-inject-perms-secret-key": "0644",
                "vault.hashicorp.com/agent-inject-template-secret-key": vault_template(s3_path, "secret_key"),
            },
        },
        "spec": {
            "serviceAccountName": "backup-job",
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "backup",
                    "image": spec["backupImage"],
                    "imagePullPolicy": "IfNotPresent",
                    "env": env,
                    "resources": resources_of(spec),
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 65532,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                }
            ],
        },
    }


def spec_hash(body):
    encoded = json.dumps(body["spec"], sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def apply_object(path, desired):
    status, current = kube("GET", path)
    if status == 404:
        code, body = kube("POST", path.rsplit("/", 1)[0], desired)
        if code not in (200, 201):
            raise RuntimeError(f"create {path} failed: {code} {body}")
        log(f"created {desired['kind']} {desired['metadata']['name']}")
        return
    if status != 200:
        raise RuntimeError(f"get {path} failed: {status} {current}")
    # Job specs are immutable. A RestoreRequest is applied once.
    if desired["kind"] == "Job":
        return
    if (current.get("metadata", {}).get("annotations") or {}).get("backup.lab.test/spec-hash") == spec_hash(desired):
        return
    desired["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
    code, body = kube("PUT", path, desired)
    if code not in (200, 201):
        raise RuntimeError(f"update {path} failed: {code} {body}")
    log(f"updated {desired['kind']} {desired['metadata']['name']}")


def patch_status(plural, name, status_body):
    data = json.dumps({"status": status_body}).encode()
    request = urllib.request.Request(
        API + f"/apis/{GROUP}/namespaces/{namespace()}/{plural}/{name}/status",
        data=data,
        method="PATCH",
    )
    request.add_header("Authorization", "Bearer " + read(TOKEN))
    request.add_header("Accept", "application/json")
    request.add_header("Content-Type", "application/merge-patch+json")
    try:
        with urllib.request.urlopen(request, context=context(), timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        log(f"status patch {name} failed: {exc.code} {exc.read().decode()[:300]}")
        return exc.code


def cronjob_for(team_obj, spec, bucket):
    team = team_obj["metadata"]["name"]
    name = f"backup-{team}-{bucket['name']}"
    desired = {
        "apiVersion": "batch/v1",
        "kind": "CronJob",
        "metadata": {
            "name": name,
            "namespace": namespace(),
            "labels": {
                "app.kubernetes.io/name": "s3-backup",
                "backup.lab.test/team": team,
                "backup.lab.test/bucket": bucket["name"],
            },
            "annotations": {},
            "ownerReferences": [owner(team_obj)],
        },
        "spec": {
            "schedule": spec["schedule"],
            "concurrencyPolicy": "Forbid",
            "successfulJobsHistoryLimit": 1,
            "failedJobsHistoryLimit": 2,
            "jobTemplate": {
                "spec": {
                    "backoffLimit": 1,
                    "ttlSecondsAfterFinished": 86400,
                    "template": pod_template(team, spec, bucket, spec.get("mode", "incremental"), []),
                }
            },
        },
    }
    desired["metadata"]["annotations"]["backup.lab.test/spec-hash"] = spec_hash(desired)
    return desired


def restore_path_error(path):
    """Same rules as services/backup/main.py restore_path_error."""
    if path is None:
        return None
    if not isinstance(path, str) or path.strip() == "" or path != path.strip():
        return "restore path is empty"
    if len(path) > 1024 or "\\" in path:
        return "restore path is unsafe"
    parts = path.split("/")
    if any(part == "" or part in (".", "..") for part in parts):
        return "restore path is unsafe"
    bucket, prefixes = parts[0], parts[1:]
    if len(bucket) > 63 or not BUCKET_RE.fullmatch(bucket):
        return "restore path is unsafe"
    if any(not SEGMENT_RE.fullmatch(part) for part in prefixes):
        return "restore path is unsafe"
    return None


def rejection_reason(spec):
    """Return a status message when a RestoreRequest must not start a Job."""
    target = spec.get("restoreTarget") or "new-bucket"
    confirm = bool(spec.get("confirm"))
    source = spec.get("from") or "latest"
    bucket = spec.get("bucket") or ""
    if source != "latest" and not TIMESTAMP_RE.fullmatch(source):
        return "from must be latest or YYYYMMDD_HHMMSS"
    if target not in ("new-bucket", "overwrite"):
        return "restoreTarget must be new-bucket or overwrite"
    if "restorePath" in spec and spec.get("restorePath") is not None:
        path = spec.get("restorePath")
        error = restore_path_error(path)
        if error:
            return error
        if path.split("/", 1)[0] == bucket and not (target == "overwrite" and confirm):
            return "restorePath overwrites the source bucket; set restoreTarget overwrite and confirm true"
    if target == "overwrite" and not confirm:
        return "overwrite requires confirm: true"
    return None


def restore_env(spec):
    source = spec.get("from") or "latest"
    target = spec.get("restoreTarget") or "new-bucket"
    extra = [
        {"name": "RESTORE_TARGET", "value": target},
        {"name": "CONFIRM", "value": "true" if spec.get("confirm") else "false"},
    ]
    if source and source != "latest":
        extra.append({"name": "RESTORE_TIMESTAMP", "value": source})
    restore_path = spec.get("restorePath")
    if restore_path:
        extra.append({"name": "RESTORE_PATH", "value": restore_path})
    return extra


def job_for(request, settings):
    spec = request["spec"]
    team = spec["team"]
    bucket_name = spec["bucket"]
    backup = None
    for item in items("TeamBackup"):
        if item["metadata"]["name"] == team:
            backup = item
            break
    if backup is None:
        raise RuntimeError(f"TeamBackup {team} not found")
    bucket = None
    for item in backup["spec"].get("buckets", []):
        if item["name"] == bucket_name:
            bucket = item
            break
    if bucket is None:
        raise RuntimeError(f"bucket {bucket_name} is not on TeamBackup {team}")
    team_spec = effective_spec(backup, settings)
    bucket = None
    for item in team_spec.get("buckets", []):
        if item["name"] == bucket_name:
            bucket = item
            break
    extra = restore_env(spec)
    name = f"restore-{request['metadata']['name']}"
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": namespace(),
            "labels": {
                "app.kubernetes.io/name": "s3-backup",
                "backup.lab.test/team": team,
                "backup.lab.test/bucket": bucket_name,
                "backup.lab.test/restore": "true",
            },
            "ownerReferences": [owner(request)],
        },
        "spec": {
            "backoffLimit": 1,
            "ttlSecondsAfterFinished": 86400,
            "template": pod_template(team, team_spec, bucket, "restore", extra),
        },
    }


def reconcile_backups(settings):
    desired_names = set()
    for team in items("TeamBackup"):
        names = []
        spec = effective_spec(team, settings)
        for bucket in spec.get("buckets", []):
            desired = cronjob_for(team, spec, bucket)
            name = desired["metadata"]["name"]
            desired_names.add(name)
            names.append(name)
            apply_object(f"/apis/batch/v1/namespaces/{namespace()}/cronjobs/{name}", desired)
        current = (team.get("status") or {}).get("cronJobs")
        if current != names:
            patch_status("teambackups", team["metadata"]["name"], {"cronJobs": names})
    status, body = kube("GET", f"/apis/batch/v1/namespaces/{namespace()}/cronjobs")
    if status != 200:
        raise RuntimeError(f"list cronjobs failed: {status} {body}")
    for cron in body.get("items", []):
        labels = cron["metadata"].get("labels") or {}
        if labels.get("app.kubernetes.io/name") != "s3-backup":
            continue
        if labels.get("backup.lab.test/restore") == "true":
            continue
        name = cron["metadata"]["name"]
        if name in desired_names:
            continue
        code, detail = kube("DELETE", f"/apis/batch/v1/namespaces/{namespace()}/cronjobs/{name}")
        log(f"deleted cronjob {name}: {code} {detail if code not in (200, 202) else ''}")


def reconcile_restores(settings):
    for request in items("RestoreRequest"):
        spec = request.get("spec") or {}
        name = request["metadata"]["name"]
        status = request.get("status") or {}
        reason = rejection_reason(spec)
        if reason:
            if status.get("phase") != "Rejected" or status.get("message") != reason:
                patch_status("restorerequests", name, {"phase": "Rejected", "message": reason})
            continue
        if status.get("jobName"):
            continue
        desired = job_for(request, settings)
        job_name = desired["metadata"]["name"]
        apply_object(f"/apis/batch/v1/namespaces/{namespace()}/jobs/{job_name}", desired)
        patch_status("restorerequests", name, {"phase": "Running", "jobName": job_name})


def reconcile():
    settings = load_settings()
    reconcile_backups(settings)
    reconcile_restores(settings)


def main():
    log(f"backup controller watching {namespace()} settings={SETTINGS}")
    while True:
        try:
            reconcile()
        except Exception as exc:
            log(f"reconcile error: {exc}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
