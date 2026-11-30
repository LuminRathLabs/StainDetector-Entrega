from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from coco_overlap_fixer import (  # noqa: E402
    App,
    _co_build_context_annotations,
    _co_match_coco_images_to_context,
    _lab_build_prefetch_order,
    _sigint_exit_enabled,
)


class CocoImportHelpersTests(unittest.TestCase):
    def test_sigint_exit_disabled_by_default(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=False):
            self.assertFalse(_sigint_exit_enabled())

    def test_sigint_exit_enabled_for_truthy_env_values(self) -> None:
        with mock.patch.dict("os.environ", {"MRB_ALLOW_SIGINT_EXIT": "true"}, clear=False):
            self.assertTrue(_sigint_exit_enabled())

    def test_prefetch_order_prioritizes_nearby_next_and_previous_images(self) -> None:
        ordered = _lab_build_prefetch_order(["i0", "i1", "i2", "i3", "i4"], center_idx=2, radius=2)

        self.assertEqual(ordered, ["i2", "i3", "i1", "i4", "i0"])

    def test_prefetch_order_wraps_around_and_avoids_duplicates(self) -> None:
        ordered = _lab_build_prefetch_order(["i0", "i1", "i2", "i3"], center_idx=0, radius=10)

        self.assertEqual(ordered, ["i0", "i1", "i3", "i2"])

    def test_match_exact_display_name(self) -> None:
        result = _co_match_coco_images_to_context(
            [{"id": 1, "file_name": "img_001.png"}],
            [{"key": "u1", "display_name": "img_001.png"}],
        )

        self.assertEqual(result["matches"], {1: "u1"})
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["ambiguous"], [])

    def test_match_falls_back_to_basename(self) -> None:
        result = _co_match_coco_images_to_context(
            [{"id": 3, "file_name": "subset/img_003.png"}],
            [{"key": "u3", "display_name": "img_003.png"}],
        )

        self.assertEqual(result["matches"], {3: "u3"})
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["ambiguous"], [])

    def test_match_reports_missing_images(self) -> None:
        result = _co_match_coco_images_to_context(
            [{"id": 4, "file_name": "img_missing.png"}],
            [{"key": "u1", "display_name": "img_001.png"}],
        )

        self.assertEqual(result["matches"], {})
        self.assertEqual(result["missing"], ["img_missing.png"])
        self.assertEqual(result["ambiguous"], [])

    def test_match_reports_ambiguous_duplicate_context_names(self) -> None:
        result = _co_match_coco_images_to_context(
            [{"id": 5, "file_name": "img_dup.png"}],
            [
                {"key": "u1", "display_name": "img_dup.png"},
                {"key": "u2", "display_name": "img_dup.png"},
            ],
        )

        self.assertEqual(result["matches"], {})
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["ambiguous"], ["img_dup.png"])

    def test_build_context_annotations_replaces_only_matched_images(self) -> None:
        coco_data = {
            "annotations": [
                {"image_id": 1, "category_id": 10, "segmentation": [[0, 0, 1, 0, 1, 1]]},
                {"image_id": 1, "category_id": 11, "segmentation": {"counts": "abc", "size": [2, 2]}},
                {"image_id": 2, "category_id": 10, "segmentation": "invalid"},
                {"image_id": 3, "category_id": 10, "segmentation": [[2, 2, 3, 2, 3, 3]]},
            ],
            "cat_id_to_name": {
                10: "Clase_A",
                11: "Clase_B",
            },
        }

        result = _co_build_context_annotations(coco_data, {1: "u1", 2: "u2"})

        self.assertEqual(set(result["annotations_by_key"].keys()), {"u1", "u2"})
        self.assertEqual(result["annotations_by_key"]["u2"], [])
        self.assertEqual(
            result["annotations_by_key"]["u1"],
            [
                {"class": "Clase_A", "segmentation": [[0, 0, 1, 0, 1, 1]], "type": "poly"},
                {"class": "Clase_B", "segmentation": {"counts": "abc", "size": [2, 2]}, "type": "brush"},
            ],
        )
        self.assertEqual(result["imported_annotations"], 2)
        self.assertEqual(result["invalid_annotations"], 1)


class CocoImportAppFlowTests(unittest.TestCase):
    class _LoadCocoStub:
        def __init__(self, mode: str, image_keys: list[str]) -> None:
            self._pm_mode = mode
            self._lab_img_files = list(image_keys)
            self._parsed = {
                "images": [{"id": 1, "file_name": "img_001.png"}],
                "annotations": [],
                "categories": [],
                "cat_id_to_name": {},
                "image_id_to_file_name": {1: "img_001.png"},
                "images_dir": "C:/tmp/images",
            }
            self.saved_current = False
            self.import_calls = 0
            self.quick_session_calls = 0
            self.last_import_payload = None
            self.last_quick_payload = None

        def _pm_is_project_mode(self) -> bool:
            return self._pm_mode == "project"

        def _pm_get_current_task(self):
            if self._pm_mode == "project":
                return {"images": [{"uid": "img_001.png", "display_name": "img_001.png"}]}
            return None

        def _lab_parse_coco_file(self, path):
            self.parsed_path = path
            return self._parsed

        def _lab_save_current(self):
            self.saved_current = True

        def _lab_import_coco_into_active_context(self, payload):
            self.import_calls += 1
            self.last_import_payload = payload
            return {}

        def _lab_load_coco_as_quick_session(self, payload):
            self.quick_session_calls += 1
            self.last_quick_payload = payload

    @mock.patch("coco_overlap_fixer.messagebox.showwarning")
    @mock.patch("coco_overlap_fixer.messagebox.showerror")
    @mock.patch("coco_overlap_fixer.filedialog.askopenfilename", return_value="C:/tmp/instances.json")
    def test_lab_load_coco_keeps_project_mode_and_imports_contextually(self, _ask, _err, _warn) -> None:
        stub = self._LoadCocoStub(mode="project", image_keys=["img_001.png"])

        App._lab_load_coco(stub)

        self.assertEqual(stub._pm_mode, "project")
        self.assertTrue(stub.saved_current)
        self.assertEqual(stub.import_calls, 1)
        self.assertEqual(stub.quick_session_calls, 0)
        self.assertEqual(stub.last_import_payload["image_id_to_file_name"], {1: "img_001.png"})

    @mock.patch("coco_overlap_fixer.messagebox.showwarning")
    @mock.patch("coco_overlap_fixer.messagebox.showerror")
    @mock.patch("coco_overlap_fixer.filedialog.askopenfilename", return_value="C:/tmp/instances.json")
    def test_lab_load_coco_uses_legacy_quick_session_when_quick_is_empty(self, _ask, _err, _warn) -> None:
        stub = self._LoadCocoStub(mode="quick", image_keys=[])

        App._lab_load_coco(stub)

        self.assertTrue(stub.saved_current)
        self.assertEqual(stub.import_calls, 0)
        self.assertEqual(stub.quick_session_calls, 1)
        self.assertEqual(stub.last_quick_payload["image_id_to_file_name"], {1: "img_001.png"})

    def test_sync_classes_does_not_duplicate_existing_names(self) -> None:
        class SyncStub:
            def __init__(self) -> None:
                self._lab_classes = [{"name": "Clase_B", "color": "#111111"}]
                self._lab_class_aliases = {}
                self.refreshed = False
                self.touched = False

            _lab_class_norm_key = App._lab_class_norm_key
            _lab_find_class_index = App._lab_find_class_index
            _lab_resolve_class_name = App._lab_resolve_class_name

            def _pm_is_project_mode(self) -> bool:
                return False

            def _lab_refresh_cls_lb(self) -> None:
                self.refreshed = True

            def _pm_touch(self) -> None:
                self.touched = True

        stub = SyncStub()

        added = App._lab_sync_classes_from_model(
            stub,
            {
                1: "Clase_B",
                2: "Clase_Nueva",
            },
            touch=False,
        )

        self.assertEqual(added, 1)
        self.assertEqual([c["name"] for c in stub._lab_classes], ["Clase_B", "Clase_Nueva"])
        self.assertTrue(stub.refreshed)
        self.assertFalse(stub.touched)


if __name__ == "__main__":
    unittest.main()
