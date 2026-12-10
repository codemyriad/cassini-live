"""Pinned-inventory support contract; no network and no Docker needed."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "check_nc_support", Path(__file__).resolve().parents[1] / "scripts/check_nc_support.py"
)
nc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nc)


def inventory(minimum="33.0.9", maximum_major=35, reference="nc35", majors=(33, 34, 35)):
    return {
        "schema": 1,
        "minimum": minimum,
        "maximum_major": maximum_major,
        "reference": reference,
        "baselines": [
            {"id": f"nc{m}", "nextcloud_version": minimum if m == nc.major(minimum)
             else f"{m}.0.0"}
            for m in majors
        ],
    }


class LockTest(unittest.TestCase):
    def test_committed_lock_parses(self):
        lock = nc.read_lock(nc.LOCK)
        self.assertEqual(lock["repo"].count("/"), 1)
        self.assertEqual(len(lock["sha"]), 40)

    def test_rejects_short_or_symbolic_ref(self):
        for sha in ("main", "0357de6b", ""):
            with self.assertRaises(AssertionError):
                nc.read_lock(self.lock_file(sha))

    def lock_file(self, sha):
        handle = tempfile.NamedTemporaryFile("w", suffix=".lock", delete=False)
        self.addCleanup(Path(handle.name).unlink)
        handle.write(f"# comment\nrepo=codemyriad/gocassini\nsha={sha}\n")
        handle.close()
        return handle.name


class ValidateTest(unittest.TestCase):
    def test_accepts_contiguous_baselines(self):
        self.assertEqual(nc.validate(inventory()), (33, 35))

    def test_rejects_a_major_hole(self):
        with self.assertRaises(AssertionError):
            nc.validate(inventory(majors=(33, 35)))

    def test_rejects_missing_exact_minimum(self):
        policy = inventory()
        policy["baselines"][0]["nextcloud_version"] = "33.0.8"
        with self.assertRaises(AssertionError):
            nc.validate(policy)

    def test_rejects_unknown_reference(self):
        with self.assertRaises(AssertionError):
            nc.validate(inventory(reference="nc36"))


class ManifestCase(unittest.TestCase):
    """check() against a manifest written for the test, not the repo's own: the
    committed manifest is checked by .github/workflows/nc-support.yml, which
    knows whether the pull request may run ahead of the inventory."""

    def manifest(self, minimum="33", maximum="35"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "appinfo").mkdir()
        (root / "appinfo/info.xml").write_text(
            "<info><dependencies>"
            f'<nextcloud min-version="{minimum}" max-version="{maximum}"/>'
            "</dependencies></info>"
        )
        self.enterContext(mock.patch.object(nc, "ROOT", root))

    def run_check(self, *args, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            nc.check(*args, **kwargs)
        return output.getvalue()


class CheckTest(ManifestCase):
    def test_manifest_matches_the_pinned_window(self):
        self.manifest()
        self.assertIn("matches the pinned harness inventory", self.run_check(inventory()))

    def test_rejects_a_wider_advertised_window(self):
        self.manifest()
        with self.assertRaises(AssertionError):
            nc.check(inventory(maximum_major=36, reference="nc36", majors=(33, 34, 35, 36)))

    def test_rejects_a_raised_minimum(self):
        self.manifest()
        with self.assertRaises(AssertionError):
            nc.check(inventory(minimum="34.0.0", reference="nc35", majors=(34, 35)))

    def test_rejects_a_manifest_ahead_of_the_inventory(self):
        self.manifest(maximum="36")
        with self.assertRaises(AssertionError):
            nc.check(inventory())


class AllowUnreleasedTest(ManifestCase):
    def test_accepts_a_manifest_ahead_of_the_inventory(self):
        self.manifest(maximum="36")
        output = self.run_check(inventory(), allow_unreleased=True)
        self.assertIn("33..36 runs ahead of the pinned harness inventory (33..35)", output)
        self.assertIn("no locked baseline tests Nextcloud 36..36", output)

    def test_a_matching_manifest_still_passes(self):
        self.manifest()
        output = self.run_check(inventory(), allow_unreleased=True)
        self.assertIn("matches the pinned harness inventory", output)

    def test_still_rejects_a_manifest_behind_the_inventory(self):
        self.manifest(maximum="34")
        with self.assertRaises(AssertionError):
            nc.check(inventory(), allow_unreleased=True)

    def test_still_rejects_another_minimum(self):
        for minimum in ("32", "34"):
            self.manifest(minimum=minimum, maximum="36")
            with self.assertRaises(AssertionError):
                nc.check(inventory(), allow_unreleased=True)


class MatrixTest(unittest.TestCase):
    def legs(self, tier):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            nc.matrix(inventory(), tier)
        return [leg["baseline"] for leg in json.loads(output.getvalue())["include"]]

    def test_all_runs_every_baseline(self):
        self.assertEqual(self.legs("all"), ["nc33", "nc34", "nc35"])

    def test_pr_runs_reference_and_exact_minimum(self):
        self.assertEqual(self.legs("pr"), ["nc33", "nc35"])

    def test_pr_deduplicates_when_reference_is_the_minimum(self):
        output = io.StringIO()
        policy = inventory(minimum="35.0.0", reference="nc35", majors=(35,))
        with contextlib.redirect_stdout(output):
            nc.matrix(policy, "pr")
        self.assertEqual(json.loads(output.getvalue()), {"include": [{"baseline": "nc35"}]})


class CliTest(ManifestCase):
    def inventory_file(self):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(Path(handle.name).unlink)
        json.dump(inventory(), handle)
        handle.close()
        return handle.name

    def test_check_reads_a_local_inventory(self):
        self.manifest()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            nc.main(["--inventory", self.inventory_file(), "check"])
        self.assertIn("matches the pinned harness inventory", output.getvalue())

    def test_allow_unreleased_is_opt_in(self):
        self.manifest(maximum="36")
        with self.assertRaises(AssertionError):
            nc.main(["--inventory", self.inventory_file(), "check"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            nc.main(["--inventory", self.inventory_file(), "check", "--allow-unreleased"])
        self.assertIn("runs ahead of the pinned harness inventory", output.getvalue())


if __name__ == "__main__":
    unittest.main()
