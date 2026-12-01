import os
import unittest
from pathlib import Path

import main


class PlanTest(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.copy()
        os.environ.update(
            {
                "S3_ENDPOINT": "http://seaweed-s3.seaweedfs.svc:8333",
                "S3_BUCKET": "warehouse",
                "S3_ACCESS_KEY": "stub-access",
                "S3_SECRET_KEY": "stub-secret",
                "AZURE_SAS_URL": "https://stub.blob.core.windows.net/backups?sig=stub",
                "TEAM": "analytics",
                "BACKUP_MODE": "full",
                "RESTORE_TIMESTAMP": "",
                "RESTORE_TARGET": "new-bucket",
                "CONFIRM": "false",
            }
        )
        os.environ.pop("RESTORE_PATH", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def plan(self):
        return main.build_plan("/tmp/rclone.conf")

    def test_container_and_defaults(self):
        self.assertEqual(main.container_name(os.environ["AZURE_SAS_URL"]), "backups")
        command, _ = self.plan()
        self.assertEqual(command[1], "copy")
        self.assertIn("--transfers", command)
        self.assertEqual(command[command.index("--transfers") + 1], "4")
        self.assertEqual(command[command.index("--checkers") + 1], "8")
        self.assertEqual(command[command.index("--s3-chunk-size") + 1], "16M")
        self.assertIn("dest:backups/analytics/warehouse/current", command)

    def test_incremental_archives_changes(self):
        os.environ["BACKUP_MODE"] = "incremental"
        command, summary = self.plan()
        self.assertEqual(command[1], "sync")
        self.assertIn("--backup-dir", command)
        archive = command[command.index("--backup-dir") + 1]
        self.assertTrue(archive.startswith("dest:backups/analytics/warehouse/archive/"))
        self.assertIn("archive", summary)

    def test_restore_new_bucket(self):
        os.environ["BACKUP_MODE"] = "restore"
        os.environ["RESTORE_TIMESTAMP"] = "20261201_120000"
        command, _ = self.plan()
        self.assertEqual(command[1], "copy")
        self.assertEqual(command[2], "dest:backups/analytics/warehouse/archive/20261201_120000")
        self.assertEqual(command[3], "source:warehouse-restore-20261201_120000")

    def test_overwrite_requires_confirm_and_uses_copy(self):
        os.environ["BACKUP_MODE"] = "restore"
        os.environ["RESTORE_TARGET"] = "overwrite"
        with self.assertRaises(SystemExit):
            self.plan()
        os.environ["CONFIRM"] = "true"
        command, _ = self.plan()
        self.assertEqual(command[1], "copy")
        self.assertNotIn("sync", command)
        self.assertEqual(command[3], "source:warehouse")

    def test_restore_path_replaces_default_bucket(self):
        os.environ["BACKUP_MODE"] = "restore"
        os.environ["RESTORE_PATH"] = "recovered/warehouse"
        command, _ = self.plan()
        self.assertEqual(command[1], "copy")
        self.assertEqual(command[2], "dest:backups/analytics/warehouse/current")
        self.assertEqual(command[3], "source:recovered/warehouse")

    def test_restore_path_rejects_empty_traversal_and_source_bucket(self):
        os.environ["BACKUP_MODE"] = "restore"
        for unsafe in ("", "  ", "/tmp/out", "../other", "warehouse/../other", "warehouse", "warehouse/prefix"):
            os.environ["RESTORE_PATH"] = unsafe
            with self.assertRaises(SystemExit):
                self.plan()
        os.environ["RESTORE_TARGET"] = "overwrite"
        os.environ["CONFIRM"] = "true"
        os.environ["RESTORE_PATH"] = "warehouse/prefix"
        command, _ = self.plan()
        self.assertEqual(command[3], "source:warehouse/prefix")

    def test_restore_timestamp_must_be_compact(self):
        os.environ["BACKUP_MODE"] = "restore"
        os.environ["RESTORE_TIMESTAMP"] = "archive/../other"
        with self.assertRaises(SystemExit):
            self.plan()

    def test_list_archive(self):
        os.environ["BACKUP_MODE"] = "list"
        command, _ = self.plan()
        self.assertEqual(command[:3], ["rclone", "lsd", "dest:backups/analytics/warehouse/archive"])

    def test_config_fill_does_not_interpret_sas(self):
        rendered = main.fill_config("sas = {azure_sas_url}\n", {"azure_sas_url": "https://x/c?sig=abc{not}"})
        self.assertIn("sig=abc{not}", rendered)


class TemplateTest(unittest.TestCase):
    def test_template_placeholders(self):
        text = Path(__file__).with_name("rclone.conf.template").read_text()
        for key in ("s3_endpoint", "s3_access_key", "s3_secret_key", "s3_region", "azure_sas_url"):
            self.assertIn("{" + key + "}", text)


if __name__ == "__main__":
    unittest.main()
