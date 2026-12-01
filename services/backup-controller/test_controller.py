import unittest

import controller


class RestoreValidationTest(unittest.TestCase):
    def spec(self, **overrides):
        body = {"team": "analytics", "bucket": "warehouse", "from": "latest", "restoreTarget": "new-bucket"}
        body.update(overrides)
        return body

    def test_defaults_are_accepted(self):
        self.assertIsNone(controller.rejection_reason(self.spec()))

    def test_overwrite_requires_confirm(self):
        self.assertEqual(
            controller.rejection_reason(self.spec(restoreTarget="overwrite")),
            "overwrite requires confirm: true",
        )
        self.assertIsNone(controller.rejection_reason(self.spec(restoreTarget="overwrite", confirm=True)))

    def test_restore_path_is_passed_and_guarded(self):
        accepted = self.spec(restorePath="recovered/warehouse")
        self.assertIsNone(controller.rejection_reason(accepted))
        names = {item["name"]: item["value"] for item in controller.restore_env(accepted)}
        self.assertEqual(names["RESTORE_PATH"], "recovered/warehouse")
        self.assertEqual(names["RESTORE_TARGET"], "new-bucket")
        self.assertNotIn("RESTORE_TIMESTAMP", names)

        self.assertEqual(
            controller.rejection_reason(self.spec(restorePath="warehouse")),
            "restorePath overwrites the source bucket; set restoreTarget overwrite and confirm true",
        )
        self.assertEqual(
            controller.rejection_reason(self.spec(restorePath="warehouse/prefix")),
            "restorePath overwrites the source bucket; set restoreTarget overwrite and confirm true",
        )
        allowed = self.spec(restoreTarget="overwrite", confirm=True, restorePath="warehouse/prefix")
        self.assertIsNone(controller.rejection_reason(allowed))
        names = {item["name"]: item["value"] for item in controller.restore_env(allowed)}
        self.assertEqual(names["RESTORE_PATH"], "warehouse/prefix")
        self.assertEqual(names["CONFIRM"], "true")

    def test_unsafe_path_and_timestamp(self):
        for unsafe in ("", "../other", "/abs", "Warehouse", "ok/../no"):
            reason = controller.rejection_reason(self.spec(restorePath=unsafe))
            self.assertIn("restore path", reason)
        self.assertEqual(
            controller.rejection_reason(self.spec(**{"from": "not-a-timestamp"})),
            "from must be latest or YYYYMMDD_HHMMSS",
        )
        stamped = self.spec(**{"from": "20261201_120000"})
        self.assertIsNone(controller.rejection_reason(stamped))
        names = {item["name"]: item["value"] for item in controller.restore_env(stamped)}
        self.assertEqual(names["RESTORE_TIMESTAMP"], "20261201_120000")


class SettingsTest(unittest.TestCase):
    def settings(self):
        return {
            "s3Endpoint": "http://seaweed-s3.seaweedfs.svc:8333",
            "s3Region": "us-east-1",
            "schedule": "0 2 * * *",
            "mode": "incremental",
            "backupImage": "harbor.lab.test/lab/s3-backup:current",
            "controllerImage": "harbor.lab.test/lab/backup-controller:current",
            "vaultMount": "secret",
            "vaultRole": "backups",
            "cpuRequest": "10m",
            "memoryRequest": "64Mi",
            "cpuLimit": "200m",
            "memoryLimit": "256Mi",
        }

    def team(self, spec):
        return {"metadata": {"name": "analytics"}, "spec": spec}

    def test_short_team_uses_convention_and_settings(self):
        spec = controller.effective_spec(self.team({"buckets": [{"name": "warehouse"}, {"name": "raw"}]}), self.settings())
        self.assertEqual(spec["s3Endpoint"], "http://seaweed-s3.seaweedfs.svc:8333")
        self.assertEqual(spec["schedule"], "0 2 * * *")
        self.assertEqual(spec["mode"], "incremental")
        self.assertEqual(spec["azure"]["vaultPath"], "secret/data/teams/analytics/azure-blob")
        self.assertEqual(spec["buckets"][0]["s3VaultPath"], "secret/data/teams/analytics/s3/warehouse")
        self.assertEqual(spec["buckets"][1]["s3VaultPath"], "secret/data/teams/analytics/s3/raw")
        self.assertEqual(spec["resources"]["requests"]["cpu"], "10m")
        self.assertEqual(spec["resources"]["limits"]["memory"], "256Mi")
        self.assertEqual(spec["backupImage"], "harbor.lab.test/lab/s3-backup:current")
        self.assertEqual(spec["vaultRole"], "backups")

    def test_team_values_override_settings(self):
        spec = controller.effective_spec(
            self.team(
                {
                    "schedule": "15 4 * * *",
                    "s3Endpoint": "http://other:8333",
                    "azure": {"vaultPath": "secret/data/custom/azure"},
                    "buckets": [{"name": "warehouse", "s3VaultPath": "secret/data/custom/warehouse"}],
                    "resources": {"requests": {"cpu": "50m"}},
                }
            ),
            self.settings(),
        )
        self.assertEqual(spec["schedule"], "15 4 * * *")
        self.assertEqual(spec["s3Endpoint"], "http://other:8333")
        self.assertEqual(spec["azure"]["vaultPath"], "secret/data/custom/azure")
        self.assertEqual(spec["buckets"][0]["s3VaultPath"], "secret/data/custom/warehouse")
        self.assertEqual(spec["resources"]["requests"]["cpu"], "50m")
        self.assertEqual(spec["resources"]["requests"]["memory"], "64Mi")


if __name__ == "__main__":
    unittest.main()
