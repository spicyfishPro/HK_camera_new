"""离线演练签名增量生成、下载、安装、拒绝与回退。"""
from __future__ import annotations

import io
import json
import random
import tempfile
import threading
import unittest
import urllib.error
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import update_delta as delta
from core import update_install as install
from core import update_package as pkg
from core import updates
from scripts import build_deltas, package_windows, sign_update
from test_updates import Response, contents, create_app, write


class DeltaTests(unittest.TestCase):
    source = "3.0.1"
    target = "3.3.2"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / "拍照 目录"
        self.new = self.work / "待发行"
        self.out = self.work / "发布"
        self.key = Ed25519PrivateKey.generate()
        self.enterContext(patch.object(pkg, "RELEASE_PUBLIC_KEY", self.key.public_key().public_bytes_raw()))
        create_app(self.root, self.source)
        create_app(self.new, self.target)
        data = random.Random(200).randbytes(128 * 1024)
        for path in (self.root, self.new):
            write(path / "_internal/unchanged.dll", data)
            write(path / "_internal/empty", b"")
        write(self.root / pkg.EXE, data)
        write(self.new / pkg.EXE, data[:45000] + b"insert" + data[45017:])
        write(self.root / "_internal/old.dll", b"old")
        write(self.new / "_internal/new/新建.dll", b"new")
        write(self.new / "_internal/new/empty.dat", b"")
        with redirect_stdout(io.StringIO()):
            self.baseline = self.package(self.root, self.source)
            sign_update.sign_release(self.baseline, self.source, self.key)
            self.archive = self.package(self.new, self.target)
            self.delta = build_deltas.build_delta(self.baseline, self.archive)
        self.signature, proofs = sign_update.sign_release(self.archive, self.target, self.key)
        self.proof = proofs[self.source]
        self.digest = pkg.file_hash(self.archive)
        self.delta_digest = pkg.file_hash(self.delta)
        self.url = updates.Release(self.target).url
        self.delta_url = updates.Release(self.target).delta_url(self.source)
        self.responses = {}
        assets = []
        for file in (self.archive, self.archive.with_suffix(".zip.sha256"),
                     self.archive.with_suffix(".zip.sig"), self.delta, self.delta.with_suffix(".delta.sig")):
            url = f"{updates.WEB}/download/v{self.target}/{file.name}"
            self.responses[url] = file.read_bytes()
            assets.append({"name": file.name, "browser_download_url": url, "size": file.stat().st_size,
                           "digest": "sha256:" + pkg.file_hash(file), "state": "uploaded"})
        self.meta = dict(tag_name="v" + self.target, draft=False, prerelease=False, assets=assets)
        self.release = updates._parse_release(self.meta, self.source)
        self.requests = []
        self.modes = []
        self.cancel = threading.Event()
        self.personal = {"自选照片/拍照.tif": b"photo", "capture-progress/queue.sqlite3": b"queue",
                         "logs/capture_log.csv": b"log", "calibration/a.bin": b"calibration",
                         "field-tags-local.sqlite3": b"tags", "device-v1.dat": b"device"}
        for name, content in self.personal.items():
            write(self.root / name, content)
        self.old = contents(self.root)

    def package(self, root, version):
        with patch.object(package_windows, "APP_VERSION", version):
            package_windows.package(root, self.out)
        return self.out / pkg.asset_name(version)

    def respond(self, url, timeout=12):
        self.requests.append(url)
        if url == updates.API:
            return Response(json.dumps(self.meta).encode(), url)
        data = self.responses[url]
        if isinstance(data, BaseException):
            raise data
        return Response(data, url)

    def fetch(self, release=None, progress=lambda *_: None):
        with patch.object(updates, "_open", side_effect=self.respond):
            return updates.download(release or self.release, self.root, self.cancel, progress,
                                    status=self.modes.append)

    def apply(self, pending):
        install.replace_program(pending.stage, pending.version, pending.digest, pending.signature)

    def test_signed_skip_version_round_trip_no_zip_and_exact_installation(self):
        with patch.object(updates, "_open", side_effect=self.respond):
            release = updates.check_latest(self.source)
        self.assertEqual([updates.API], self.requests)
        self.assertEqual(release.delta.source, self.source)
        self.assertLess(release.delta.size, release.size // 5)
        with zipfile.ZipFile(self.delta) as bundle:
            changes = json.loads(bundle.read(delta.PLAN))["changes"]
            self.assertNotIn("_internal/unchanged.dll", changes)
            self.assertTrue(any(start >= 0 for start, _ in changes[pkg.EXE]))
            self.assertNotIn("_internal/old.dll", changes)
        progress = Mock()
        pending = self.fetch(release, progress)
        self.assertEqual(self.requests[1:], [self.url + ".sha256", self.url + ".sig",
                                            self.delta_url + ".sig", self.delta_url])
        self.assertEqual(self.modes, ["增量更新"])
        self.assertEqual(pending.source, self.source)
        self.assertEqual(pending.size, release.delta.size)
        self.assertFalse((pending.stage / install.ARCHIVE).exists())
        self.assertEqual(contents(self.root), self.old)
        progress.assert_called_with(pending.size, pending.size)
        with patch.object(install, "launch_and_wait"), patch.object(install, "wait_for_exit"):
            install.run_after_exit(pending.stage, 101, pending.version, pending.digest, pending.signature)
        self.assertEqual(contents(self.root), {**contents(self.new), **self.personal})
        self.assertTrue((pending.stage / "done").is_file())
        install.discard_download(pending.stage)
        self.assertFalse(pending.stage.exists())

    def test_api_limited_probe_and_no_digest(self):
        for release in [updates.Release(self.target), self.release]:
            with self.subTest(release=release):
                if release.size:
                    self.meta["assets"][-2].pop("digest")
                    release = updates._parse_release(self.meta, self.source)
                pending = self.fetch(release)
                self.assertEqual(pending.source, self.source)
                self.assertNotIn(self.url, self.requests)
                install.discard_download(pending.stage)
                self.assertFalse(pending.stage.exists())

    def test_absent_mismatched_or_oversized_delta_uses_full_only(self):
        full = self.meta["assets"][:-2]
        patch_asset, sig = self.meta["assets"][-2:]
        for optional in ([], [patch_asset], [sig], [patch_asset, sig, sig],
                         [dict(patch_asset, state="new"), sig], [dict(patch_asset, size=-1), sig],
                         [dict(patch_asset, size=self.release.size), sig], [dict(patch_asset, digest="bad"), sig],
                         [dict(patch_asset, browser_download_url="https://evil.invalid/"), sig],
                         [patch_asset, dict(sig, size=1)]):
            release = updates._parse_release(dict(self.meta, assets=full + optional), self.source)
            self.assertIsNone(release.delta)
        release = updates._parse_release(self.meta, "3.2")
        self.assertIsNone(release.delta)
        pending = self.fetch(release)
        self.assertEqual(self.requests, [self.url + ".sha256", self.url + ".sig", self.url])
        self.assertIsNone(pending.source)
        self.assertTrue((pending.stage / install.ARCHIVE).exists())

    def test_missing_corrupt_or_invalid_delta_falls_back_once_and_cleans_up(self):
        urls = self.responses.copy()
        for key, value in ((self.delta_url, urllib.error.HTTPError(self.delta_url, 404, "", {}, None)),
                           (self.delta_url, ConnectionResetError()), (self.delta_url, b"short"),
                           (self.delta_url, bytes(self.release.delta.size)),
                           (self.delta_url + ".sig", bytes(64)), (self.delta_url + ".sig", b"short")):
            with self.subTest(error=type(value)):
                self.requests.clear()
                self.responses = {**urls, key: value}
                pending = self.fetch()
                self.assertEqual(self.requests.count(self.url), 1)
                self.assertIn("完整包", self.modes[-1])
                self.assertIsNone(pending.source)
                self.assertEqual(list(pending.stage.iterdir()), [pending.stage / install.ARCHIVE])
                install.discard_download(pending.stage)
                self.assertEqual(contents(self.root), self.old)

    def test_bad_full_signature_and_bad_fallback_keep_original(self):
        self.responses[self.url + ".sig"] = bytes(64)
        with self.assertRaisesRegex(pkg.UpdateError, "签名"):
            self.fetch()
        self.assertNotIn(self.delta_url, self.requests)
        self.responses[self.url + ".sig"] = self.signature
        self.responses[self.delta_url] = b"corrupt"
        self.responses[self.url] = b"corrupt"
        with self.assertRaises(pkg.UpdateError):
            self.fetch()
        self.assertEqual(self.requests.count(self.url), 1)
        self.assertEqual(contents(self.root), self.old)
        self.assertFalse(list(self.root.glob(".rgb-update-*")))

    def test_cancel_disk_full_and_private_file_do_not_trigger_full_download(self):
        with self.assertRaises(updates.Cancelled):
            self.fetch(progress=lambda *_: self.cancel.set())
        self.cancel.clear()
        with patch("shutil.disk_usage", return_value=Mock(free=0)), self.assertRaises(pkg.InsufficientSpace):
            self.fetch()
        self.assertNotIn(self.url, self.requests)
        self.assertFalse(list(self.root.glob(".rgb-update-*")))
        self.requests.clear()
        write(self.root / "_internal/private.jpg", b"private")
        with self.assertRaisesRegex(pkg.UpdateError, "个人文件"):
            self.fetch()
        self.assertEqual(self.requests, [])

    def test_helper_rejects_tampering_or_changes_after_download(self):
        for name in (delta.DELTA, delta.DELTA_SIG, install.ARCHIVE):
            pending = self.fetch()
            (pending.stage / name).write_bytes(b"x" * 64)
            with self.assertRaises(pkg.UpdateError):
                self.apply(pending)
            self.assertEqual(contents(self.root), self.old)
        pending = self.fetch()
        write(self.root / "_internal/unchanged.dll", b"modified")
        with self.assertRaisesRegex(pkg.UpdateError, "变化"):
            self.apply(pending)
        self.assertEqual((self.root / "_internal/unchanged.dll").read_bytes(), b"modified")

    def test_failed_start_restores_all_previous_files(self):
        pending = self.fetch()
        with patch.object(install, "launch_and_wait", side_effect=OSError()), self.assertRaisesRegex(
                pkg.UpdateError, "回退"):
            self.apply(pending)
        self.assertEqual(contents(self.root), self.old)

    def test_same_version_different_build_falls_back_to_full(self):
        write(self.root / pkg.EXE, b"another build")
        write(self.root / pkg.MANIFEST, json.dumps(pkg.installed_files(self.root)).encode())
        pending = self.fetch()
        self.assertIsNone(pending.source)
        self.assertIn(self.url, self.requests)
        self.assertEqual((self.root / pkg.EXE).read_bytes(), b"another build")

    def test_invalid_base_signature_not_used_by_builder(self):
        self.baseline.with_suffix(".zip.sig").write_bytes(bytes(64))
        with self.assertRaisesRegex(pkg.UpdateError, "签名"):
            build_deltas.build_delta(self.baseline, self.archive)

    def test_reproducible_generation_and_recent_baselines(self):
        # 模拟 CI 的正式版列表。忽略预览版、新版、旧协议和更早的第四个基准。
        versions = ("3.0", "3.1.2", "3.0.1", "3.2", "3.3.2", "3.3.1", "2.10")
        releases, replies = [], {}
        for version in versions:
            r = updates.Release(version)
            replies[r.url] = self.baseline.read_bytes()
            replies[r.url + ".sig"] = self.baseline.with_suffix(".zip.sig").read_bytes()
            releases.append({"draft": False, "prerelease": version == "3.3.1", "tag_name": "v" + version,
                             "assets": [{"name": r.name, "size": self.baseline.stat().st_size,
                                         "state": "uploaded", "browser_download_url": r.url,
                                         "digest": "sha256:" + pkg.file_hash(self.baseline)}]})
        replies[updates.API.removesuffix("/latest") + "?per_page=20"] = json.dumps(releases).encode()
        with patch.object(updates, "_open", side_effect=lambda url, **_: Response(replies[url], url)):
            paths = list(build_deltas.recent_bases(self.archive, self.work))
        self.assertEqual([p.name for p in paths], [pkg.asset_name(v) for v in ("3.2", "3.1.2", "3.0.1")])
        self.assertTrue(all(not p.exists() for p in paths))
        second = self.work / self.archive.name
        second.write_bytes(self.archive.read_bytes())
        with redirect_stdout(io.StringIO()):
            duplicate = build_deltas.build_delta(self.baseline, second)
        self.assertEqual(duplicate.read_bytes(), self.delta.read_bytes())

    def test_cancel_before_next_read_and_during_delta_validation(self):
        original = updates.verify_delta

        def cancel_validation(*args, **kwargs):
            self.cancel.set()
            return original(*args, **kwargs)

        with patch.object(updates, "verify_delta", side_effect=cancel_validation), self.assertRaises(
                updates.Cancelled):
            self.fetch()
        self.assertNotIn(self.url, self.requests)
        self.assertFalse(list(self.root.glob(".rgb-update-*")))
        self.cancel.clear()
        self.requests.clear()
        original_hash = pkg.file_hash

        def cancel_while_hashing(path):
            self.cancel.set()
            return original_hash(path)

        with patch.object(pkg, "file_hash", side_effect=cancel_while_hashing) as hasher, self.assertRaises(
                updates.Cancelled):
            self.fetch()
        hasher.assert_called_once()
        self.assertEqual(self.requests, [])

    def test_signer_rejects_a_manifest_not_matching_real_files(self):
        other = self.work / self.archive.name
        with zipfile.ZipFile(self.archive) as src, zipfile.ZipFile(other, "x") as dst:
            for name in src.namelist():
                dst.writestr(name, src.read(name) if name != pkg.EXE else b"wrong executable")
        other.with_suffix(".zip.sha256").write_text(f"{pkg.file_hash(other)}  {other.name}", encoding="ascii")
        with self.assertRaisesRegex(pkg.UpdateError, "清单"):
            sign_update.sign_release(other, self.target, self.key)
        self.assertFalse(other.with_suffix(".zip.sig").exists())

    def test_foreign_target_manifest_not_signed_even_when_files_match(self):
        with zipfile.ZipFile(self.delta) as bundle:
            members = {name: bundle.read(name) for name in bundle.namelist()}
        members[pkg.MANIFEST] += b" "
        with zipfile.ZipFile(self.delta, "w") as bundle:
            for name, data in members.items():
                bundle.writestr(name, data)
        with self.assertRaisesRegex(pkg.UpdateError, "不一致"):
            sign_update.sign_release(self.archive, self.target, self.key)
        self.assertEqual(self.delta.with_suffix(".delta.sig").read_bytes(), self.proof)

    def test_stale_patch_preflight_cannot_replace_newer_installation(self):
        pending = self.fetch()
        real_verify = delta.verify_delta

        def change_after_verify(*args, **kwargs):
            real_verify(*args, **kwargs)
            # 另一个更新器恰好完成了一个不同的有效安装。
            write(self.root / pkg.INSTALL, b"intermediate release")
            write(self.root / pkg.MANIFEST, json.dumps(pkg.installed_files(self.root)).encode())

        with patch.object(install, "verify_delta", side_effect=change_after_verify), self.assertRaisesRegex(
                pkg.UpdateError, "原程序已变化"):
            self.apply(pending)
        self.assertEqual((self.root / pkg.INSTALL).read_bytes(), b"intermediate release")
        self.assertFalse((pending.stage / install.BACKUP).exists())

    def test_signatures_are_bound_to_variant_and_full_package(self):
        for source, target, digest in (("3.0", self.target, self.digest),
                                       (self.source, "3.4", self.digest),
                                       (self.source, self.target, "0" * 64)):
            message = delta.delta_message(source, target, digest, self.delta_digest)
            with self.assertRaisesRegex(pkg.UpdateError, "签名"):
                pkg.verify_release_message(message, self.proof)
        with self.assertRaises(pkg.UpdateError):
            delta.delta_name(self.source, self.source)
        with self.assertRaises(pkg.UpdateError):
            delta.delta_name("../3.0", self.target)

    def test_signed_invalid_recipe_is_never_installed(self):
        with zipfile.ZipFile(self.delta) as z:
            original = {k: z.read(k) for k in z.namelist()}
        base = pkg.check_installed(self.root, self.target)
        for problem in ("extra", "data", "duplicate", "path", "collision", "source", "target",
                        "big", "negative", "offset", "boolean", "missing", "short", "oversized"):
            with self.subTest(problem=problem):
                members = original.copy()
                plan = json.loads(members[delta.PLAN])
                files = json.loads(members[pkg.MANIFEST])
                changes = plan["changes"]
                if problem == "extra":
                    members["../bad"] = b"unexpected"
                elif problem == "data":
                    members[delta.DATA] = bytes(len(original[delta.DATA]))
                elif problem == "duplicate":
                    members[pkg.MANIFEST] = b'{"INSTALL.txt":"bad",' + original[pkg.MANIFEST][1:]
                elif problem in ("path", "collision"):
                    files["_internal/../bad" if problem == "path" else "_internal/UNCHANGED.dll"] = "0" * 64
                    members[pkg.MANIFEST] = json.dumps(files).encode()
                elif problem == "source":
                    plan["source"] = "3.0"
                elif problem == "target":
                    plan["target"] = "9.0"
                elif problem == "missing":
                    changes.pop("_internal/new/empty.dat")
                elif problem == "short":
                    members[delta.DATA] = members[delta.DATA][:-1]
                else:
                    part = {"big": [0, pkg.MAX_CONTENT + 1], "negative": [-3, 30],
                            "offset": [pkg.MAX_CONTENT, 10], "boolean": [False, True],
                            "oversized": [0, pkg.MAX_CONTENT]}[problem]
                    changes[pkg.EXE].append(part)
                members[delta.PLAN] = json.dumps(plan).encode()
                bad = self.work / "bad.delta"
                with zipfile.ZipFile(bad, "w") as z:
                    for name, data in members.items():
                        z.writestr(name, data)
                proof = self.key.sign(delta.delta_message(self.source, self.target, self.digest, pkg.file_hash(bad)))
                with self.assertRaises(pkg.UpdateError):
                    delta.verify_delta(bad, self.root, base, self.target, self.digest, self.signature, proof)
                self.assertEqual(contents(self.root), self.old)
