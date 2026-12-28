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

    def simulate(self, *, existing=False, published=(), error=None):
        assets = self.packages + self.sources
        pending = [package for package in self.packages if package not in published]
        urls = {package: ("https://api.nuget.org/v3-flatcontainer/"
                          f"dotkt.build.jre.{host}/{self.version}/{package.name.lower()}")
                for host, package in zip(sorted(self.manifest["platforms"]), self.packages)}
        commands, pushes, probes, downloads, verified = [], [], [], [], []
        certificate_url = "https://api.nuget.org/v3-index/repository-signatures/5.0.0/index.json"
        fingerprints, fingerprint_requests = ("a1" * 32, "c3" * 32), []
        downloaded = None

        def output(args, **kwargs):
            nonlocal downloaded
            if args[0] == "git":
                moved = error == "moved" or (error == "moved-after-probe" and probes == self.packages)
                commit = "other" if moved else self.commit
                return f"{commit}\trefs/tags/{self.tag}^{{}}\n"
            if args[0] == "curl":
                if args[-1] == certificate_url:
                    self.assertFalse(probes)
                    self.assertFalse(pushes)
                    self.assertFalse(fingerprint_requests)
                    fingerprint_requests.append(args[-1])
                    certificates = [] if error == "empty-certificate-index" else [
                        {"fingerprints": {"2.16.840.1.101.3.4.2.1": fingerprint}}
                        for fingerprint in fingerprints
                    ]
                    return json.dumps({"signingCertificates": certificates})
                self.assertEqual(args[-5:-2], ["--write-out", "%{http_code}", "-o"])
                if "--retry" in args:
                    self.assertEqual(pushes, pending)
                    self.assertIn("--fail", args)
                    self.assertIn("--retry-all-errors", args)
                    self.assertGreater(int(args[args.index("--retry") + 1]), 0)
                    self.assertIn("--retry-max-time", args)
                    package = pending[len(downloads)]
                    downloads.append(package)
                    self.assertEqual(args[-1], urls[package])
                    if error == "missing":
                        raise subprocess.CalledProcessError(22, args)
                else:
                    self.assertFalse(pushes)
                    package = self.packages[len(probes)]
                    probes.append(package)
                    self.assertEqual(args[-1], urls[package])
                    if error == "http-error":
                        return "503"
                    if error == "transport-error":
                        raise subprocess.CalledProcessError(28, args)
                    if package not in published:
                        return "404"
                Path(args[-2]).write_bytes(b"repository-signed bytes")
                downloaded = package
                return "200"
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
                                            "--api-key", "dummy"])
                self.assertEqual(probes, self.packages)
                self.assertFalse(downloads)
                pushes.append(args[3])
                if error == "push" and len(pushes) == 2:
                    return subprocess.CompletedProcess(args, 1)
            if args[:3] == ["dotnet", "nuget", "verify"]:
                self.assertEqual(args[3:-1], ["--all", "--force-english-output",
                                              "--certificate-fingerprint", fingerprints[0],
                                              "--certificate-fingerprint", fingerprints[1]])
                self.assertEqual(Path(args[-1]).read_bytes(), b"repository-signed bytes")
                if error == "invalid-signature":
                    return subprocess.CompletedProcess(args, 1, "NU3004: The package is not signed.")
                if error == "foreign-certificate":
                    return subprocess.CompletedProcess(args, 1, "NU3034: No matching signing certificate.")
                verified.append(downloaded)
                with downloaded.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha512").digest()
                if error == "conflict":
                    digest = hashlib.sha512(b"different version contents").digest()
                content_hash = base64.b64encode(digest).decode("ascii")
                signature = "Author" if error == "author-only" else "Repository"
                if error == "author-and-repository":
                    signature = "Author\nSignature type: Repository"
                suffix = " (different)" if error == "partial-hash" else ""
                return subprocess.CompletedProcess(
                    args, 0, f"Content hash: {content_hash}{suffix}\n"
                             f"\nSignature type: {signature}\n  SHA256 hash: {fingerprints[1].upper()}\n")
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
                    "transport-error": subprocess.CalledProcessError,
                }.get(error, ValueError)
                with self.assertRaises(exception) as failure:
                    release.publish(self.version, self.commit, self.packages, self.sources)
                self.assertNotIn("dummy", str(failure.exception))
                post_push_errors = ("missing", "invalid-signature", "author-only",
                                    "author-and-repository", "partial-hash")
                count = 2 if error == "push" else len(pending) if error in post_push_errors else 0
                self.assertEqual(pushes, pending[:count])
                self.assertEqual(downloads, pending[:int(error in post_push_errors)])
                if error == "conflict":
                    self.assertEqual(probes, self.packages)
                    self.assertIn(f"Public feed differs from the release for {published[-1].name}",
                                  str(failure.exception))
                if error == "invalid-signature":
                    self.assertIn(pending[0].name, str(failure.exception))
                    self.assertIn("NU3004: The package is not signed.", str(failure.exception))
                if error == "foreign-certificate":
                    self.assertIn("NU3034: No matching signing certificate.", str(failure.exception))
                    self.assertEqual(probes, self.packages)
                if error == "empty-certificate-index":
                    self.assertIn("Invalid NuGet.org repository signing certificate fingerprints", str(failure.exception))
                    self.assertFalse(probes)
                if error in ("key", "main-tag", "branch", "moved"):
                    self.assertFalse(commands)
                if error in ("key", "main-tag", "branch", "moved", "draft", "source", "asset"):
                    self.assertFalse(probes)
                return
            release.publish(self.version, self.commit, self.packages, self.sources)
        creates = [c for c in commands if c[:3] == ["gh", "release", "create"]]
        self.assertEqual(len(creates), int(not existing))
        if creates:
            self.assertIn("--verify-tag", creates[0])
            self.assertEqual(creates[0][-len(assets):], assets)
        self.assertEqual(probes, self.packages)
        self.assertEqual(pushes, pending)
        self.assertEqual(downloads, pending)
        self.assertEqual(verified, list(published) + pending)
        self.assertEqual(fingerprint_requests, [certificate_url])

    def test_release_and_retry(self):
        self.simulate()
        self.simulate(existing=True, published=self.packages[:2])
        self.simulate(existing=True, published=self.packages)

    def test_existing_conflict_stops_before_any_push(self):
        self.simulate(existing=True, published=self.packages[-1:], error="conflict")

    def test_unexpected_repository_certificate_stops_before_any_push(self):
        self.simulate(existing=True, published=self.packages[-1:], error="foreign-certificate")

    def test_fail_closed(self):
        for case in ("branch", "main-tag", "key", "moved", "moved-after-probe", "draft", "source",
                     "asset", "http-error", "transport-error", "push", "missing", "invalid-signature",
                     "empty-certificate-index", "author-only", "author-and-repository", "partial-hash"):
            with self.subTest(case=case):
                self.simulate(existing=True, error=case)


if __name__ == "__main__":
    unittest.main()
