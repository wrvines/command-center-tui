"""Favorites, categories, new-split keybinds, and organized GitHub per-app store installs."""
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import cc
import cc_apps as apps
import cc_catalogs as catalogs
import cc_hosts as hosts
import cc_store as store
import cc_store_tui as store_tui


class FavoritesCategoriesAndKeybindsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-phase3-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.registry = apps.Registry(
            config_dir=self.base / "config",
            cache_dir=self.base / "cache",
            data_dir=self.base / "data",
            home=self.base / "home",
            environ={"PATH": str(self.bin)},
        )

    def make_exec(self, name):
        path = self.bin / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
        return path

    def test_favorites_pin_to_top_and_categories_sort_cleanly(self):
        for name in ("btop", "opencode", "lazygit", "newsboat"):
            self.make_exec(name)
        listed = self.registry.applications()
        self.assertEqual([(a["tool"], a["category_name"]) for a in listed], [
            ("btop", "Monitoring"),
            ("opencode", "AI Agents"),
            ("lazygit", "Dev & Files"),
            ("newsboat", "Utilities"),
        ])

        # Pin newsboat and move lazygit to Monitoring
        self.registry.pin("newsboat")
        self.registry.set_category("lazygit", "Monitoring")
        updated = self.registry.applications()
        self.assertEqual(updated[0]["tool"], "newsboat")
        self.assertTrue(updated[0]["favorite"])
        self.assertIn("★ Favorites", updated[0]["category"])
        self.assertEqual([a["tool"] for a in updated[1:]], ["btop", "lazygit", "opencode"])

        # Remote favorites validate strictly
        self.assertEqual(self.registry.pin("remote:LLM:NVTOP"), "remote:llm:nvtop")
        with self.assertRaises(ValueError):
            self.registry.pin("remote:bad host:nvtop")
        self.registry.unpin("remote:llm:nvtop")
        self.assertNotIn("remote:llm:nvtop", self.registry.favorites())

    def test_pinned_remote_tools_appear_in_unified_picker_under_favorites(self):
        host_reg = hosts.HostRegistry(config_dir=self.base / "config", home=self.base / "home")
        host_reg.add_host("llm", "llm-box", name="LLM Box", role="llm", tools=["nvtop"])
        self.registry.pin("remote:llm:nvtop")
        env = dict(os.environ, COMMAND_CENTER_HOME=str(self.base))
        with patch.dict(os.environ, env, clear=False), \
                patch.object(catalogs, "Registry", return_value=self.registry), \
                patch.object(catalogs, "choose", return_value=None) as choose:
            catalogs.apps_menu(pick=True)
        rows = choose.call_args.args[0]
        self.assertEqual(rows[0].get("panel"), "shell")
        self.assertTrue(any(row.get("remote_fav", {}).get("host") == "llm" and
                            row.get("remote_fav", {}).get("tool") == "nvtop" for row in rows))
        self.assertTrue(any(row.get("catalogs") for row in rows))

    def test_zellij_config_binds_splits_to_unified_picker_and_s_to_shell(self):
        text = cc.zellij_config_content("linux")
        self.assertNotIn("{{CC_PANEL}}", text)
        self.assertNotIn("{{CC_LAUNCHER}}", text)
        self.assertIn('bind "a" "A"', text)
        self.assertIn(cc.kdl_string(ROOT / "bin/cc-panel"), text)
        self.assertIn('direction "Right"', text)
        self.assertIn('direction "Down"', text)
        self.assertIn('bind "s" { NewPane; SwitchToMode "Locked"; }', text)

    def test_terminal_trove_403_reports_cloudflare_block_clearly(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "Cloudflare browser check"):
                catalogs.load_catalog("terminal-trove", cache_dir=Path(temp),
                                      fetch=lambda url: (_ for _ in ()).throw(ValueError("HTTP 403")))


class GitHubStoreInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-store-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

    def test_parse_github_repo_and_asset_ranking(self):
        self.assertEqual(store.parse_github_repo("https://github.com/aristocratos/btop"), ("aristocratos", "btop"))
        self.assertEqual(store.parse_github_repo("https://github.com/owner/tool.git"), ("owner", "tool"))
        self.assertEqual(store.parse_github_repo("owner/tool"), ("owner", "tool"))
        self.assertIsNone(store.parse_github_repo("https://example.com/owner/tool"))
        self.assertIsNone(store.parse_github_repo("http://github.com/owner/tool"))
        self.assertIsNone(store.parse_github_repo("owner/.."))

        assets = [
            {"name": "tool-v1-windows-x86_64.zip", "url": "https://example.com/w", "size": 10},
            {"name": "tool-v1-linux-x86_64.tar.gz.sha256", "url": "https://example.com/s", "size": 10},
            {"name": "tool-v1-linux-arm64.tar.gz", "url": "https://example.com/a", "size": 10},
            {"name": "tool-v1-linux-x86_64-musl.tar.gz", "url": "https://example.com/m", "size": 10},
            {"name": "tool-v1-linux-x86_64.deb", "url": "https://example.com/d", "size": 10},
        ]
        linux_x64 = store.select_release_assets(assets, system="linux", machine="x86_64")
        self.assertEqual([a["name"] for a in linux_x64], ["tool-v1-linux-x86_64-musl.tar.gz"])
        linux_arm = store.select_release_assets(assets, system="linux", machine="aarch64")
        self.assertEqual([a["name"] for a in linux_arm], ["tool-v1-linux-arm64.tar.gz"])

    def test_safe_extract_rejects_traversal_and_symlinks(self):
        bad_tar = self.base / "escape.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            info = tarfile.TarInfo("../outside")
            data = b"nope"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        with self.assertRaisesRegex(ValueError, "unsafe archive"):
            store.safe_extract_archive(bad_tar, self.base / "dest1")

        sym_tar = self.base / "symlink.tar.gz"
        with tarfile.open(sym_tar, "w:gz") as tf:
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        with self.assertRaisesRegex(ValueError, "link"):
            store.safe_extract_archive(sym_tar, self.base / "dest2")

        bad_zip = self.base / "escape.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.txt", "nope")
        with self.assertRaisesRegex(ValueError, "unsafe archive"):
            store.safe_extract_archive(bad_zip, self.base / "dest3")

    def test_install_github_release_and_clean_managed_uninstall(self):
        archive = self.base / "demo-v1-linux-x86_64.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            info = tarfile.TarInfo("demo-v1/demo")
            payload = b"#!/bin/sh\nprintf 'DEMO_OK\\n'\n"
            info.size = len(payload)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(payload))
            readme = tarfile.TarInfo("demo-v1/README.md")
            rbytes = b"# Demo\n"
            readme.size = len(rbytes)
            tf.addfile(readme, io.BytesIO(rbytes))

        data_dir = self.base / "state/data"
        config_dir = self.base / "state/config"
        installed = store.install_github_release(
            "owner", "demo",
            {"name": archive.name, "url": "https://github.com/owner/demo/releases/download/v1/" + archive.name},
            data_dir=data_dir,
            downloader=lambda url, dest: dest.write_bytes(archive.read_bytes()),
        )
        self.assertEqual(installed["dir"], data_dir / "apps/demo")
        self.assertEqual([p.name for p in installed["executables"]], ["demo"])

        reg = apps.Registry(config_dir=config_dir, data_dir=data_dir, cache_dir=self.base / "state/cache",
                            home=self.base / "home", environ={"PATH": "/usr/bin:/bin"})
        reg.register("demo", [str(installed["executables"][0])], managed_dir="demo")
        self.assertEqual(reg.resolve("demo")["managed_dir"], "demo")

        # Uninstall cleanly removes the managed app directory and unregisters launcher
        with patch.dict(os.environ, {"COMMAND_CENTER_HOME": str(self.base / "state")}), \
                patch.object(catalogs, "Registry", return_value=reg), \
                patch.object(catalogs, "choose", return_value={"uninstall": True}), \
                patch("builtins.input", return_value=""):
            catalogs.uninstall_app("demo")
        self.assertFalse((data_dir / "apps/demo").exists())
        self.assertEqual(reg.applications(), [])

    def test_clone_github_repo_organizes_folder_and_reads_readme_without_running_scripts(self):
        # Create a disposable local git repo and patch the repo URL inside clone_github_repo via git insteadOf
        origin = self.base / "origin-repo"
        origin.mkdir()
        git_env = dict(
            os.environ,
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.invalid",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.invalid",
        )
        subprocess.run(["git", "init", str(origin)], env=git_env, check=True, capture_output=True)
        (origin / "README.md").write_text("# Cool TUI\nRun cargo build\n")
        tool = origin / "cooltui"
        tool.write_text("#!/bin/sh\necho ok\n")
        tool.chmod(0o755)
        subprocess.run(["git", "-C", str(origin), "add", "."], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(origin), "commit", "-m", "init"], env=git_env, check=True, capture_output=True)

        real_run = subprocess.run

        def redirect_clone(cmd, **kwargs):
            # Rewrite only the https://github.com/owner/cooltui.git URL to our local fixture repo
            rewritten = [str(origin) if arg == "https://github.com/owner/cooltui.git" else arg for arg in cmd]
            return real_run(rewritten, **kwargs)

        data_dir = self.base / "data"
        with patch.object(store.subprocess, "run", side_effect=redirect_clone):
            cloned = store.clone_github_repo("owner", "cooltui", data_dir=data_dir)
        self.assertEqual(cloned["dir"], data_dir / "apps/cooltui")
        self.assertIn("Cool TUI", cloned["readme"])
        self.assertEqual([p.name for p in cloned["executables"]], ["cooltui"])


class VisualAppStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-store-tui-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        app = self.bin / "btop"
        app.write_text("#!/bin/sh\nexit 0\n")
        app.chmod(0o755)
        self.app_reg = apps.Registry(
            config_dir=self.base / "config", cache_dir=self.base / "cache",
            data_dir=self.base / "data", home=self.base / "home", environ={"PATH": str(self.bin)},
        )
        self.host_reg = hosts.HostRegistry(config_dir=self.base / "config", home=self.base / "home")
        self.host_reg.add_host("llm", "llm-box", name="LLM Inference", role="llm", tools=["nvtop"])
        self.app_reg.pin("remote:llm:nvtop")

    def test_store_items_filtering_and_markup_escaping(self):
        installed = store_tui.build_installed_items(app_registry=self.app_reg, host_registry=self.host_reg)
        self.assertEqual(installed[0]["kind"], "remote")
        self.assertTrue(installed[0]["favorite"])
        self.assertEqual(installed[1]["id"], "btop")

        remotes = store_tui.build_remote_items(app_registry=self.app_reg, host_registry=self.host_reg)
        self.assertEqual([r["tool"] for r in remotes], ["nvtop", None])
        self.assertTrue(remotes[0]["favorite"])

        filtered = store_tui.filter_store_items(installed, "llm nvtop")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["host"], "llm")

        # Untrusted brackets in catalog text must be escaped so Rich markup cannot be injected
        detail = store_tui.format_item_detail(
            dict(kind="catalog", name="tool[red]bad", category="TUI",
                 description="desc [bold]x[/bold]", url="https://github.com/owner/tool"),
            release_info=dict(tag="v1.0", matched_assets=[dict(name="tool-linux-x86_64.tar.gz", size=20480)], body="Fixed [bug]"),
        )
        self.assertIn(r"tool\[red]bad", detail)
        self.assertIn(r"\[bold]x\[/bold]", detail)
        self.assertIn("tool-linux-x86_64.tar.gz", detail)

    def test_store_cli_list_works_without_tty_or_textual(self):
        env = dict(os.environ, COMMAND_CENTER_HOME=str(self.base), PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        res = subprocess.run([str(ROOT / "bin/command-center"), "store", "--list"],
                             env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("llm: nvtop", res.stdout)
        self.assertIn("btop", res.stdout)


if __name__ == "__main__":
    unittest.main()
