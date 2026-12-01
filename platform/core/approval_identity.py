"""Application identity comparisons for independent approvals."""

from unicodedata import normalize


def canonical_identity(value):
    return normalize("NFKC", normalize("NFKC", value).casefold()).strip()


def independently_reviewed(requested_by, reviewed_by):
    return bool(reviewed_by and canonical_identity(reviewed_by)
                and canonical_identity(reviewed_by) != canonical_identity(requested_by))
