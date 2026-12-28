"""Exercise release selection and ordering without credentials or network access."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eng"))
import release


class ReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((release.HERE / "jre.json").read_text())
        cls.version = cls.manifest["version"]
        cls.tag = "jre-v" + cls.version
        cls.commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        cls.directory = ROOT / "build/jre" / cls.version
        cls.packages, cls.sources = release.check_inputs(cls.manifest, cls.directory, cls.commit)

    def test_provenance(self):
        hosts = self.manifest["platforms"]
        self.assertEqual(len(self.packages), len(hosts))
        scripts = json.loads((release.HERE / "build-sources.json").read_text())
        expected = {f"temurin-build-{sha}.tar.gz" for sha in scripts}
        expected.update(self.manifest["sources"][p["releaseName"]]["archiveName"] for p in hosts.values())
        self.assertEqual({source.name for source in self.sources}, expected)
        with self.assertRaises(ValueError):
            release.check_inputs(self.manifest, self.directory, "wrong-commit")

    def test_build_source_pins(self):
        pins = json.loads((release.HERE / "build-sources.json").read_text())
        revision = next(iter(pins))
        wrong = dict(pins[revision], url=f"https://example.org/{revision}")
        for case, changed, message in [
            ("missing", {k: v for k, v in pins.items() if k != revision}, "BUILD_SOURCE"),
            ("unused", pins | {"unused": {}}, "BUILD_SOURCE"),
            ("repository", pins | {revision: wrong}, "Incorrect build source"),
        ]:
            with self.subTest(case=case), patch.object(Path, "read_text", return_value=json.dumps(changed)):
                with self.assertRaisesRegex(ValueError, message):
                    release.check_inputs(self.manifest, self.directory, self.commit)

    def test_incomplete_host_set(self):
        hosts = dict(self.manifest["platforms"])
        del hosts["linux-musl-arm64"]
        with self.assertRaisesRegex(ValueError, "host set"):
            release.check_inputs(dict(self.manifest, platforms=hosts), self.directory, self.commit)

    def test_incomplete_runtime(self):
        with ZipFile(io.BytesIO(), "w") as package:
            package.writestr("jre/bin/java", "wrong launcher")
            with self.assertRaisesRegex(KeyError, "java.exe"):
                release.check_runtime(package, "win-arm64", self.manifest["platforms"]["win-arm64"])

    def simulate(self, *, existing=False, error=None):
        assets = self.packages + self.sources
        commands, pushes, downloads, verified = [], [], [], []

        def output(args, **kwargs):
            if args[0] == "git":
                commit = "other" if error == "moved" else self.commit
                return f"{commit}\trefs/tags/{self.tag}^{{}}\n"
            return json.dumps({"isDraft": error == "draft"})

        def run(args, **kwargs):
            commands.append(args)
            if args[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(args, int(not existing))
            if args[:3] == ["gh", "release", "download"]:
                directory = Path(args[-1])
                for asset in assets:
                    target = directory / asset.name
                    if ((error == "source" and asset == self.sources[-1])
                            or (error == "asset" and asset == self.packages[-1])):
                        target.write_bytes(b"truncated")
                    else:
                        target.symlink_to(asset)
            if args[:3] == ["dotnet", "nuget", "push"]:
                self.assertEqual(args[4:], ["--source", "https://api.nuget.org/v3/index.json",
                                            "--api-key", "dummy", "--skip-duplicate"])
                self.assertFalse(downloads)
                pushes.append(args[3])
                if error == "push" and len(pushes) == 2:
                    return subprocess.CompletedProcess(args, 1)
            if args[0] == "curl":
                self.assertEqual(pushes, self.packages)
                self.assertIn("--retry-all-errors", args)
                self.assertGreater(int(args[args.index("--retry") + 1]), 0)
                self.assertIn("--retry-max-time", args)
                downloads.append(args[-1])
                self.assertTrue(kwargs["check"])
                if error == "missing":
                    raise subprocess.CalledProcessError(22, args)
                Path(args[-2]).write_bytes(b"repository-signed bytes")
            if args[:3] == ["dotnet", "nuget", "verify"]:
                self.assertEqual(args[3:-1], ["--all", "--force-english-output"])
                self.assertTrue(kwargs["check"])
                self.assertEqual(Path(args[-1]).read_bytes(), b"repository-signed bytes")
                self.assertEqual(len(downloads), len(verified) + 1)
                if error == "invalid-signature":
                    raise subprocess.CalledProcessError(1, args)
                package = self.packages[len(verified)]
                verified.append(package)
                with package.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha512").digest()
                if error == "conflict":
                    digest = hashlib.sha512(b"different version contents").digest()
                content_hash = base64.b64encode(digest).decode("ascii")
                signature = "Author" if error == "author-only" else "Repository"
                suffix = " (different)" if error == "partial-hash" else ""
                return subprocess.CompletedProcess(
                    args, 0, f"  Signature type: {signature}\n  Content hash: {content_hash}{suffix}\n")
            return subprocess.CompletedProcess(args, 0)

        ref = "refs/tags/" + self.tag
        if error == "branch":
            ref = "refs/heads/main"
        if error == "main-tag":
            ref = "refs/tags/v1.0.0"
        key = "" if error == "key" else "dummy"
        with patch.dict(os.environ, GITHUB_REF=ref, NUGET_API_KEY=key), \
                patch.object(subprocess, "run", run), patch.object(subprocess, "check_output", output):
            if error:
                exception = {
                    "push": RuntimeError,
                    "missing": subprocess.CalledProcessError,
                    "invalid-signature": subprocess.CalledProcessError,
                }.get(error, ValueError)
                with self.assertRaises(exception) as failure:
                    release.publish(self.version, self.commit, self.packages, self.sources)
                self.assertNotIn("dummy", str(failure.exception))
                feed_errors = ("conflict", "missing", "invalid-signature", "author-only", "partial-hash")
                count = 2 if error == "push" else len(self.packages) if error in feed_errors else 0
                self.assertEqual(pushes, self.packages[:count])
                self.assertEqual(len(downloads), int(error in feed_errors))
                if error in ("key", "main-tag", "branch", "moved"):
                    self.assertFalse(commands)
                return
            release.publish(self.version, self.commit, self.packages, self.sources)
        creates = [c for c in commands if c[:3] == ["gh", "release", "create"]]
        self.assertEqual(len(creates), int(not existing))
        if creates:
            self.assertIn("--verify-tag", creates[0])
            self.assertEqual(creates[0][-len(assets):], assets)
        self.assertEqual(pushes, self.packages)
        self.assertEqual(downloads, [
            f"https://api.nuget.org/v3-flatcontainer/dotkt.build.jre.{host}/{self.version}/{package.name.lower()}"
            for host, package in zip(sorted(self.manifest["platforms"]), self.packages)
        ])
        self.assertEqual(verified, self.packages)

    def test_release_and_retry(self):
        self.simulate()
        self.simulate(existing=True)

    def test_fail_closed(self):
        for case in ("branch", "main-tag", "key", "moved", "draft", "source", "asset", "push",
                     "missing", "invalid-signature", "author-only", "conflict", "partial-hash"):
            with self.subTest(case=case):
                self.simulate(existing=True, error=case)


if __name__ == "__main__":
    unittest.main()
