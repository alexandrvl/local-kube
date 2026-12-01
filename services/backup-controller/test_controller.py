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


if __name__ == "__main__":
    unittest.main()
