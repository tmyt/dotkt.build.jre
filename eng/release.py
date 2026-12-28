"""Check the JRE release inputs. Only --publish on the matching tag performs uploads."""
import argparse
import base64
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
from xml.etree import ElementTree
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
FEED = "https://api.nuget.org/v3/index.json"
FLAT_CONTAINER = "https://api.nuget.org/v3-flatcontainer"
REPOSITORY_SIGNATURES = "https://api.nuget.org/v3-index/repository-signatures/5.0.0/index.json"
SHA256_OID = "2.16.840.1.101.3.4.2.1"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


HOSTS = {f"{platform}-{arch}" for platform in ("linux", "linux-musl", "osx", "win") for arch in ("x64", "arm64")}


def check_runtime(package, rid, entry):
    launcher = "java.exe" if rid.startswith("win-") else "java"
    for path in (f"bin/{launcher}", "release", "NOTICE", "legal/java.base/LICENSE"):
        if not package.getinfo(f"jre/{path}").file_size:
            raise ValueError(f"Empty runtime file for {rid}: {path}")
    expected = f'JAVA_RUNTIME_VERSION="{entry["openjdkVersion"]}"'
    lines = package.read("jre/release").decode().splitlines()
    if expected not in lines:
        raise ValueError(f"Unexpected Java version for {rid}")
    if 'BUILD_SOURCE_REPO="https://github.com/adoptium/temurin-build.git"' not in lines:
        raise ValueError(f"Unexpected build source repository for {rid}")
    commits = [m[1] for line in lines if (m := re.fullmatch(r'BUILD_SOURCE="git:([0-9a-f]{40})"', line))]
    if len(commits) != 1:
        raise ValueError(f"Missing or ambiguous build source commit for {rid}")
    return commits[0]


def check_inputs(manifest, directory, commit):
    version = manifest["version"]
    revisions = set()
    packages = []
    sources = []
    platforms = manifest["platforms"]
    if set(platforms) != HOSTS:
        raise ValueError(f"Unexpected JRE host set: {set(platforms) ^ HOSTS}")
    for rid in sorted(platforms):
        name = f"DotKt.Build.Jre.{rid}"
        path = directory / "packages" / f"{name}.{version}.nupkg"
        with ZipFile(path) as package:
            metadata = ElementTree.fromstring(package.read(f"{name}.nuspec")).find("{*}metadata")
            if (metadata.findtext("{*}id") != name or metadata.findtext("{*}version") != version
                    or metadata.find("{*}repository").get("commit") != commit
                    or json.loads(package.read("jre.json")) != manifest):
                raise ValueError(f"Incorrect package identity or provenance for {path}")
            revisions.add(check_runtime(package, rid, platforms[rid]))
        packages.append(path)
    scripts = json.loads((HERE / "build-sources.json").read_text())
    if revisions != set(scripts):
        raise ValueError(f"Check eng/build-sources.json against BUILD_SOURCE: {revisions ^ set(scripts)}")
    releases = sorted({entry["releaseName"] for entry in platforms.values()})
    archives = {r: manifest["sources"][r] for r in releases}
    for revision, entry in scripts.items():
        url = f"https://codeload.github.com/adoptium/temurin-build/tar.gz/{revision}"
        if entry["archiveName"] != f"temurin-build-{revision}.tar.gz" or entry["url"] != url:
            raise ValueError(f"Incorrect build source for {revision}")
    for key, source in (archives | scripts).items():
        path = directory / "sources" / source["archiveName"]
        if path.parent != directory / "sources" or not path.name.endswith(".tar.gz") or digest(path) != source["sha256"]:
            raise ValueError(f"Incorrect source archive for {key}")
        sources.append(path)
    return packages, sources


def check_tag(tag, commit):
    # Resolve the annotated tag again after verification.
    ref = f"refs/tags/{tag}^{{}}"
    remote = subprocess.check_output(["git", "ls-remote", "--tags", "origin", ref], text=True)
    if remote.split() != [commit, ref]:
        raise ValueError(f"Expected annotated tag {tag} pointing at {commit}")


def signing_fingerprints():
    data = subprocess.check_output(
        ["curl", "-fsS", "--max-time", "30", REPOSITORY_SIGNATURES], text=True)
    certificates = json.loads(data)["signingCertificates"]
    fingerprints = {cert["fingerprints"][SHA256_OID] for cert in certificates}
    if not fingerprints or any(not re.fullmatch(r"[0-9a-f]{64}", thumbprint) for thumbprint in fingerprints):
        raise ValueError("Invalid NuGet.org repository signing certificate fingerprints")
    return fingerprints


def check_feed(package, version, directory, fingerprints, *, wait_for_index=False):
    name = package.name.removesuffix(f".{version}.nupkg").lower()
    url = f"{FLAT_CONTAINER}/{name}/{version}/{package.name.lower()}"
    downloaded = directory / "feed.nupkg"
    args = ["curl", "-sSL", "--max-time", "180"]
    if wait_for_index:
        # --fail and --retry-all-errors together retry 404s while indexing.
        args += ["--fail", "--retry", "60", "--retry-all-errors",
                 "--retry-delay", "15", "--retry-max-time", "900"]
    status = subprocess.check_output(
        [*args, "--write-out", "%{http_code}", "-o", downloaded, url], text=True)
    if status == "404" and not wait_for_index:
        return False
    if status != "200":
        raise ValueError(f"Unexpected NuGet.org HTTP status {status} for {package.name}")

    # NuGet.org signs the package. The verified content hash covers the
    # original bytes, unlike a digest of the signed download.
    verify = ["dotnet", "nuget", "verify", "--all", "--force-english-output"]
    for fingerprint in sorted(fingerprints):
        verify += ["--certificate-fingerprint", fingerprint]
    result = subprocess.run([*verify, downloaded], stdout=subprocess.PIPE, text=True)
    if result.returncode:
        raise ValueError(f"NuGet signature verification failed for {package.name} "
                         f"(exit {result.returncode}):\n{result.stdout}")
    lines = [line.lstrip() for line in result.stdout.splitlines()]
    if [line for line in lines if line.startswith("Signature type:")] != ["Signature type: Repository"]:
        raise ValueError(f"Expected only a repository signature for {package.name}")
    with package.open("rb") as stream:
        content_hash = base64.b64encode(hashlib.file_digest(stream, "sha512").digest()).decode("ascii")
    if f"Content hash: {content_hash}" not in lines:
        raise ValueError(f"Public feed differs from the release for {package.name}")
    return True


def publish(version, commit, packages, sources):
    tag = f"jre-v{version}"
    if os.environ.get("GITHUB_REF") != f"refs/tags/{tag}" or not os.environ.get("NUGET_API_KEY"):
        raise ValueError(f"Publishing requires tag {tag} and NUGET_API_KEY")
    check_tag(tag, commit)
    assets = packages + sources
    # gh creates a draft, attaches the files, then publishes. Never replace an existing release.
    if subprocess.run(["gh", "release", "view", tag], stdout=subprocess.DEVNULL).returncode:
        subprocess.run(["gh", "release", "create", tag, "--verify-tag",
                        "--title", f"DotKt.Build.Jre {version}",
                        "--notes", "Host JRE packages for kotc and their corresponding Eclipse Temurin sources and build scripts.",
                        *assets], check=True)

    # A retry after a partial feed push must use the exact bytes attached to the release.
    with tempfile.TemporaryDirectory() as tmp:
        draft = subprocess.check_output(["gh", "release", "view", tag, "--json", "isDraft"], text=True)
        if json.loads(draft)["isDraft"]:
            raise ValueError("Resolve the incomplete draft before publishing to NuGet")
        subprocess.run(["gh", "release", "download", tag, "--dir", tmp], check=True)
        for asset in assets:
            if digest(Path(tmp) / asset.name) != digest(asset):
                raise ValueError(f"Release asset differs from the tested file: {asset.name}")
        fingerprints = signing_fingerprints()
        pending = [package for package in packages if not check_feed(package, version, Path(tmp), fingerprints)]
        check_tag(tag, commit)
        for package in pending:
            # A version published since preflight must fail the push.
            # Do not include the API key in a CalledProcessError traceback.
            result = subprocess.run(["dotnet", "nuget", "push", package, "--source", FEED,
                                     "--api-key", os.environ["NUGET_API_KEY"]])
            if result.returncode:
                raise RuntimeError(f"NuGet push failed for {package.name}")
        for package in pending:
            check_feed(package, version, Path(tmp), fingerprints, wait_for_index=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    manifest = json.loads((HERE / "jre.json").read_text())
    version = manifest["version"]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    packages, sources = check_inputs(manifest, HERE.parent / "build/jre" / version, commit)
    print(f"JRE {version}: {len(packages)} host packages and {len(sources)} source archives verified")
    if args.publish:
        publish(version, commit, packages, sources)


if __name__ == "__main__":
    main()
