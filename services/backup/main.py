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
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

TRANSFERS = "4"
CHECKERS = "8"
CHUNK = "16M"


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
    source = f"{archive}/{restore_from}" if restore_from else current
    target = env("RESTORE_TARGET", "new-bucket").lower()
    if target == "overwrite":
        if env("CONFIRM", "false").lower() != "true":
            fail("overwrite restore requires CONFIRM=true")
        command = ["rclone", "copy", source, f"source:{bucket}", "--config", config_path]
        return performance(command), f"restore copy {source} -> source:{bucket}"

    if target != "new-bucket":
        fail("RESTORE_TARGET must be new-bucket or overwrite")
    suffix = restore_from or now
    restored = f"{bucket}-restore-{suffix}"
    command = ["rclone", "copy", source, f"source:{restored}", "--config", config_path]
    return performance(command), f"restore copy {source} -> source:{restored}"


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
    if command[1] == "copy" and command[3].startswith("source:") and "-restore-" in command[3]:
        subprocess.run(["rclone", "mkdir", command[3], "--config", config_path], check=False)
    run(command)
    log("completed")


if __name__ == "__main__":
    main()
