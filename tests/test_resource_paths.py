from __future__ import annotations

import sys
import tempfile
import unittest
from os.path import samefile
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from resource_paths import resolve_resource_path  # noqa: E402


class ResourcePathsTests(unittest.TestCase):
    def assertPathEqual(self, left: str, right: str) -> None:
        self.assertEqual(Path(left).name, Path(right).name)
        self.assertTrue(samefile(Path(left).parent, Path(right).parent))

    def test_dev_mode_prefers_project_root_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "StainDetector"
            app_dir = root / "app"
            config_dir = root / "config"
            app_dir.mkdir(parents=True)
            config_dir.mkdir(parents=True)
            module_file = app_dir / "detect_manchas_gui_rtsp.py"
            module_file.write_text("# stub\n", encoding="utf-8")

            resolved = resolve_resource_path(
                "../config/detect_manchas_config.json",
                is_config=True,
                module_file=str(module_file),
                frozen=False,
                cwd=str(root),
            )

            self.assertPathEqual(resolved, str(config_dir / "detect_manchas_config.json"))

    def test_frozen_mode_prefers_project_root_over_app_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "StainDetector"
            app_dir = root / "app"
            dist_dir = app_dir / "dist"
            root_config_dir = root / "config"
            legacy_app_config_dir = app_dir / "config"
            app_dir.mkdir(parents=True)
            dist_dir.mkdir(parents=True)
            root_config_dir.mkdir(parents=True)
            legacy_app_config_dir.mkdir(parents=True)
            module_file = app_dir / "detect_manchas_gui_rtsp.py"
            module_file.write_text("# stub\n", encoding="utf-8")
            exe_path = dist_dir / "viewer.exe"
            exe_path.write_text("", encoding="utf-8")

            resolved = resolve_resource_path(
                "../config/detect_manchas_config.json",
                is_config=True,
                module_file=str(module_file),
                frozen=True,
                executable_path=str(exe_path),
                cwd=str(root),
            )

            self.assertPathEqual(resolved, str(root_config_dir / "detect_manchas_config.json"))

    def test_frozen_mode_falls_back_to_nearest_existing_config_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deploy_root = Path(tmp) / "deploy"
            app_dir = deploy_root / "app"
            dist_dir = app_dir / "dist"
            legacy_config_dir = app_dir / "config"
            app_dir.mkdir(parents=True)
            dist_dir.mkdir(parents=True)
            legacy_config_dir.mkdir(parents=True)
            module_file = app_dir / "detect_manchas_gui_rtsp.py"
            module_file.write_text("# stub\n", encoding="utf-8")
            exe_path = dist_dir / "viewer.exe"
            exe_path.write_text("", encoding="utf-8")

            resolved = resolve_resource_path(
                "../config/detect_manchas_config.json",
                is_config=True,
                module_file=str(module_file),
                frozen=True,
                executable_path=str(exe_path),
                cwd=str(deploy_root),
            )

            self.assertPathEqual(resolved, str(legacy_config_dir / "detect_manchas_config.json"))


if __name__ == "__main__":
    unittest.main()
