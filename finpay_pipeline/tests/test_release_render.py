"""Offline checks for the immutable-image release artifact boundary."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from finpay_pipeline.tests import render_finpay_release
from finpay_pipeline.tests.render_finpay_release import (
    FLOW_FILES, IMAGE_ARGUMENTS, IMAGE_LINE, render_release,
)


class ReleaseRenderTests(unittest.TestCase):
    source = Path(__file__).resolve().parents[1]
    images = {
        name: f"registry.example/finpay/image-{index}@sha256:{hashlib.sha256(name.encode()).hexdigest()}"
        for index, name in enumerate(IMAGE_ARGUMENTS, start=1)
    }

    def test_all_primary_flows_have_only_immutable_images_and_preserved_contracts(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "release"
            manifest = render_release(self.source, destination, "both", self.images)
            self.assertEqual(len(manifest["flows"]), 6)
            self.assertEqual(
                set(manifest),
                {"schema_version", "pipeline", "flow_directory", "images", "flows"},
            )
            self.assertEqual(
                [item["file"] for item in manifest["flows"]],
                [
                    "finpay_cell_day_v1.yml", "finpay_cell_range_v1.yml",
                    "finpay_cell_bulk_v1.yml", "finpay_pipeline.yml",
                    "finpay_legacy_day_v1.yml", "finpay_legacy_range_v1.yml",
                ],
            )
            self.assertEqual(json.loads((destination / "release-manifest.json").read_text()), manifest)
            for item in manifest["flows"]:
                source_tree = (
                    "finpay_cluster_cell"
                    if item["file"] in FLOW_FILES["cell"]
                    else "finpay_cluster"
                )
                original = (self.source / source_tree / "workflows" / item["file"]).read_text()
                rendered = (destination / "flows" / item["file"]).read_text()
                self.assertEqual(IMAGE_LINE.sub("IMAGE", rendered), IMAGE_LINE.sub("IMAGE", original))
                self.assertEqual(item["rendered_sha256"], hashlib.sha256(rendered.encode()).hexdigest())
                for match in IMAGE_LINE.finditer(rendered):
                    self.assertIn(json.loads(match.group(2).strip()), self.images.values())

    def test_cli_resolves_sources_from_the_package_root(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            sys,
            "argv",
            ["render_finpay_release.py", "--output-directory", str(Path(temporary) / "release")],
        ), patch.object(render_finpay_release, "render_release", return_value={
            "pipeline": "cell", "flows": [],
        }) as render, patch("sys.stdout", new_callable=io.StringIO):
            render_finpay_release.main()

        self.assertEqual(render.call_args.args[0], self.source)

    def test_missing_or_mutable_mapping_fails_without_partial_artifact(self):
        for images in ({}, {name: "mutable:latest" for name in self.images}):
            with self.subTest(images=bool(images)), tempfile.TemporaryDirectory() as temporary:
                destination = Path(temporary) / "release"
                with self.assertRaisesRegex(ValueError, "immutable image required"):
                    render_release(self.source, destination, "cell", images)
                self.assertFalse(destination.exists())

    def test_rejects_existing_destination_and_source_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "must be new"):
                render_release(self.source, Path(temporary), "cell", self.images)
        for source_tree in ("finpay_cluster_cell", "finpay_cluster"):
            with self.subTest(source_tree=source_tree), self.assertRaisesRegex(
                ValueError, "outside source",
            ):
                render_release(
                    self.source,
                    self.source / source_tree / "workflows" / "not-a-release",
                    "cell", self.images,
                )

    def test_unknown_source_image_is_not_silently_deployed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "package"
            source_directory = source / "finpay_cluster_cell" / "workflows"
            source_directory.mkdir(parents=True)
            for name in FLOW_FILES["cell"]:
                (source_directory / name).write_text("id: test\ntasks:\n  - containerImage: unreviewed:latest\n")
            with self.assertRaisesRegex(ValueError, "outside the release mapping"):
                render_release(source, root / "release", "cell", self.images)
            self.assertFalse((root / "release").exists())

    def test_unsupported_inline_fields_cannot_hide_beside_known_images(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "package"
            source_directory = source / "finpay_cluster_cell" / "workflows"
            source_directory.mkdir(parents=True)
            for name in FLOW_FILES["cell"]:
                (source_directory / name).write_text(
                    "id: test\ntasks:\n  - containerImage: finpay-cell-reporting:2.0\n"
                    "  - {containerImage: unreviewed:latest}\n"
                )
            with self.assertRaisesRegex(ValueError, "unsupported image field syntax"):
                render_release(source, root / "release", "cell", self.images)
            self.assertFalse((root / "release").exists())


if __name__ == "__main__":
    unittest.main()
