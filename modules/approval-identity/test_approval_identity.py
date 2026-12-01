import unittest

from approval_identity import independently_reviewed


class ApprovalIdentityTests(unittest.TestCase):
    def test_rejects_same_subject_after_unicode_normalization(self):
        self.assertFalse(independently_reviewed("Admin", "  Ａdmin "))

    def test_rejects_blank_reviewer(self):
        self.assertFalse(independently_reviewed("requester", "  "))

    def test_accepts_distinct_subjects(self):
        self.assertTrue(independently_reviewed("requester", "reviewer"))
