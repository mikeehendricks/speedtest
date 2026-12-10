from __future__ import annotations

import io
import tarfile
import unittest

import update


REVISION = "a" * 40


def make_archive(records: list[tuple[str, bytes | None]], root: str | None = None) -> bytes:
    archive_data = io.BytesIO()
    root_name = root or f"{update.ARCHIVE_ROOT_PREFIX}{REVISION}"
    with tarfile.open(fileobj=archive_data, mode="w:gz") as archive:
        for name, body in records:
            member = tarfile.TarInfo(f"{root_name}/{name}")
            if body is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "/etc/passwd"
                archive.addfile(member)
            else:
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
    return archive_data.getvalue()


def valid_records() -> list[tuple[str, bytes]]:
    records = []
    for name in update.UPDATE_TARGETS:
        if name in {"server.py", "update.py"}:
            body = b"VALUE = 1\n"
        else:
            body = b"managed fixture\n"
        records.append((name, body))
    return records


class UpdateComparisonTests(unittest.TestCase):
    def test_fast_forward_is_available(self) -> None:
        available, reason = update._classify_comparison(
            {"status": "ahead", "ahead_by": 3, "behind_by": 0}
        )
        self.assertTrue(available)
        self.assertEqual(reason, "")

    def test_identical_revision_is_not_available(self) -> None:
        available, reason = update._classify_comparison(
            {"status": "identical", "ahead_by": 0, "behind_by": 0}
        )
        self.assertFalse(available)
        self.assertEqual(reason, "")

    def test_divergent_or_newer_install_is_never_downgraded(self) -> None:
        for comparison in (
            {"status": "diverged", "ahead_by": 1, "behind_by": 2},
            {"status": "behind", "ahead_by": 0, "behind_by": 2},
        ):
            with self.subTest(comparison=comparison):
                available, reason = update._classify_comparison(comparison)
                self.assertFalse(available)
                self.assertIn("refusing to replace", reason)

    def test_malformed_comparison_is_rejected(self) -> None:
        with self.assertRaises(update.UpdateError):
            update._classify_comparison({"status": "ahead", "ahead_by": "many", "behind_by": 0})


class UpdateArchiveTests(unittest.TestCase):
    def test_extracts_only_fixed_managed_files_from_expected_archive(self) -> None:
        files = update._source_files_from_archive(make_archive(valid_records()), REVISION)
        self.assertEqual(set(files), set(update.UPDATE_TARGETS))
        self.assertEqual(files["server.py"], b"VALUE = 1\n")

    def test_rejects_missing_managed_files(self) -> None:
        records = valid_records()[:-1]
        with self.assertRaisesRegex(update.UpdateError, "missing required files"):
            update._source_files_from_archive(make_archive(records), REVISION)

    def test_rejects_path_traversal(self) -> None:
        records = valid_records() + [("../outside", b"not allowed")]
        with self.assertRaisesRegex(update.UpdateError, "unsafe path"):
            update._source_files_from_archive(make_archive(records), REVISION)

    def test_rejects_unexpected_archive_root(self) -> None:
        with self.assertRaisesRegex(update.UpdateError, "unexpected root"):
            update._source_files_from_archive(make_archive(valid_records(), root="attacker-files"), REVISION)

    def test_rejects_duplicate_managed_paths(self) -> None:
        records = valid_records() + [("server.py", b"VALUE = 2\n")]
        with self.assertRaisesRegex(update.UpdateError, "repeats server.py"):
            update._source_files_from_archive(make_archive(records), REVISION)

    def test_rejects_links(self) -> None:
        records = valid_records() + [("static/app.js", None)]
        with self.assertRaisesRegex(update.UpdateError, "contains a link"):
            update._source_files_from_archive(make_archive(records), REVISION)

    def test_rejects_invalid_python_before_install(self) -> None:
        records = [(name, b"def broken(:\n" if name == "server.py" else body) for name, body in valid_records()]
        with self.assertRaisesRegex(update.UpdateError, "invalid Python in server.py"):
            update._source_files_from_archive(make_archive(records), REVISION)


if __name__ == "__main__":
    unittest.main()
