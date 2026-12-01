#!/usr/bin/env python3
"""Copy one Seaweed S3 bucket to Azure Blob, or copy a backup back.

Layout under the container named by the SAS URL:

    <container>/<team>/<bucket>/current/
    <container>/<team>/<bucket>/archive/<YYYYMMDD_HHMMSS>/

full copies the bucket into current/. incremental syncs current/ and moves
replaced or deleted objects into a new archive timestamp. restore copies
back. list shows archive timestamps.
"""

import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

TRANSFERS = "4"
CHECKERS = "8"
CHUNK = "16M"
TIMESTAMP_RE = re.compile(r"^\d{8}_\d{6}$")
BUCKET_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def log(message):
    print(message, flush=True)


def fail(message):
    log(message)
    sys.exit(1)


def read_secret(path):
    file = Path(path)
    if not file.is_file():
        return ""
    return file.read_text().strip()


def env(name, default=None, required=False, file_path=None):
    value = os.getenv(name) or (read_secret(file_path) if file_path else "")
    if not value and default is not None:
        value = default
    if required and not value:
        fail(f"missing {name}")
    return value


def container_name(sas_url):
    path = urlparse(sas_url).path.strip("/")
    if not path:
        fail("AZURE_SAS_URL has no container path")
    return path.split("/")[0]


def stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def restore_path_error(path):
    """Return an error for an empty or unsafe destination, else None.

    The first segment is the destination bucket. Later segments are a prefix.
    """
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


def destination_path(bucket, target, confirmed, restore_path, suffix):
    """S3 destination without the source: remote prefix."""
    if restore_path is not None:
        error = restore_path_error(restore_path)
        if error:
            fail(error)
        dest = restore_path
    elif target == "overwrite":
        dest = bucket
    else:
        dest = f"{bucket}-restore-{suffix}"
    writes_source = dest.split("/", 1)[0] == bucket
    if target == "overwrite":
        if not confirmed:
            fail("overwrite restore requires CONFIRM=true")
    elif writes_source:
        fail("restore path overwrites the source bucket; set restoreTarget overwrite and confirm true")
    return dest


def fill_config(template, values):
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", value)
    missing = [key for key in values if "{" + key + "}" in rendered]
    if missing:
        fail("rclone config still has placeholders: " + ", ".join(missing))
    return rendered


def write_config():
    template = (Path(__file__).resolve().parent / "rclone.conf.template").read_text()
    rendered = fill_config(
        template,
        {
            "s3_endpoint": env("S3_ENDPOINT", required=True),
            "s3_access_key": env("S3_ACCESS_KEY", required=True, file_path="/vault/secrets/access-key"),
            "s3_secret_key": env("S3_SECRET_KEY", required=True, file_path="/vault/secrets/secret-key"),
            "s3_region": env("S3_REGION", "us-east-1"),
            "azure_sas_url": env("AZURE_SAS_URL", required=True, file_path="/vault/secrets/azure"),
        },
    )
    path = Path("/tmp/rclone.conf")
    path.write_text(rendered)
    return str(path)


def performance(command):
    command.extend(
        [
            "--transfers",
            env("RCLONE_TRANSFERS", TRANSFERS),
            "--checkers",
            env("RCLONE_CHECKERS", CHECKERS),
            "--s3-chunk-size",
            env("RCLONE_CHUNK_SIZE", CHUNK),
            "--azureblob-chunk-size",
            env("RCLONE_CHUNK_SIZE", CHUNK),
            "--azureblob-upload-concurrency",
            env("RCLONE_AZURE_CONCURRENCY", TRANSFERS),
            "--stats",
            "30s",
            "--stats-one-line",
        ]
    )
    return command


def build_plan(config_path):
    """Return the rclone command and a log line that does not include secrets."""
    mode = env("BACKUP_MODE", "full").lower()
    bucket = env("S3_BUCKET", required=True)
    team = env("TEAM", required=True)
    sas_url = env("AZURE_SAS_URL", required=True, file_path="/vault/secrets/azure")
    container = container_name(sas_url)
    prefix = f"dest:{container}/{team}/{bucket}"
    current = f"{prefix}/current"
    archive = f"{prefix}/archive"
    now = stamp()

    if mode == "full":
        command = ["rclone", "copy", f"source:{bucket}", current, "--config", config_path]
        return performance(command), f"full copy source:{bucket} -> {current}"

    if mode == "incremental":
        archive_path = f"{archive}/{now}"
        command = [
            "rclone",
            "sync",
            f"source:{bucket}",
            current,
            "--backup-dir",
            archive_path,
            "--config",
            config_path,
        ]
        return performance(command), f"incremental sync source:{bucket} -> {current}, archive {archive_path}"

    if mode == "list":
        command = ["rclone", "lsd", archive, "--config", config_path]
        return command, f"list {archive}"

    if mode != "restore":
        fail("BACKUP_MODE must be full, incremental, restore, or list")

    restore_from = os.getenv("RESTORE_TIMESTAMP", "").strip()
    if restore_from and not TIMESTAMP_RE.fullmatch(restore_from):
        fail("RESTORE_TIMESTAMP must be YYYYMMDD_HHMMSS")
    source = f"{archive}/{restore_from}" if restore_from else current
    target = env("RESTORE_TARGET", "new-bucket").lower()
    if target not in ("new-bucket", "overwrite"):
        fail("RESTORE_TARGET must be new-bucket or overwrite")
    raw_path = os.getenv("RESTORE_PATH")
    confirmed = env("CONFIRM", "false").lower() == "true"
    dest = destination_path(bucket, target, confirmed, raw_path, restore_from or now)
    command = ["rclone", "copy", source, f"source:{dest}", "--config", config_path]
    return performance(command), f"restore copy {source} -> source:{dest}"


def run(command):
    process = subprocess.run(command, check=False)
    if process.returncode != 0:
        fail(f"rclone exited {process.returncode}")


def main():
    # Resolve secrets before writing config so file-backed keys satisfy required env.
    env("S3_ACCESS_KEY", required=True, file_path="/vault/secrets/access-key")
    env("S3_SECRET_KEY", required=True, file_path="/vault/secrets/secret-key")
    env("AZURE_SAS_URL", required=True, file_path="/vault/secrets/azure")
    os.environ.setdefault("S3_ACCESS_KEY", read_secret("/vault/secrets/access-key"))
    os.environ.setdefault("S3_SECRET_KEY", read_secret("/vault/secrets/secret-key"))
    if not os.getenv("AZURE_SAS_URL"):
        os.environ["AZURE_SAS_URL"] = read_secret("/vault/secrets/azure")
    config_path = write_config()
    command, summary = build_plan(config_path)
    log(summary)
    bucket = os.environ["S3_BUCKET"]
    # A new bucket or prefix has to exist before copy. Leave the source bucket alone.
    if (
        command[1] == "copy"
        and command[3].startswith("source:")
        and command[3] != f"source:{bucket}"
    ):
        subprocess.run(["rclone", "mkdir", command[3], "--config", config_path], check=False)
    run(command)
    log("completed")


if __name__ == "__main__":
    main()
