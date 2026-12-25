# Maintaining the private build JRE

This package family follows Eclipse Temurin 21 independently of the five
DotKt packages. Use Bash, curl, jq, tar, Python 3.11+ and the .NET 10 SDK on Linux.
Run these commands at the repository root.

```sh
eng/update-jre.sh
eng/pack.sh linux-x64
eng/pack.sh
eng/pack.sh --sources
```

Review changes to `jre.json` before packaging. The updater queries Adoptium
for each host and pins the archive and SHA-256. A host may lag behind.
The newest version determines the common package version, with fourth
component `patch * 10000 + build * 100 + revision`. When a host catches up,
the revision advances. Use `update-jre.sh --bump-revision` for packaging fixes.

With no arguments the packer builds all hosts into
`build/jre/<version>/packages`. The source step stages the matching Temurin
source archives in the sibling `sources` directory. Neither step publishes.
Check `BUILD_SOURCE` in each runtime's `release` file when updating Temurin.
Keep one entry in `eng/build-sources.json` per distinct temurin-build commit,
including its source archive URL and SHA-256. Check the archive for its build
scripts, LICENSE and NOTICE. The release checks require the exact set.
Normal CI checks all hosts and runs `eng/pack.sh --host` on each native test
runner. It never uploads runtime artifacts.

Before publication, review redistribution terms and notices for every host,
verify that the corresponding source includes all required build scripts,
and provide the verified sources alongside the binaries on the distribution
server. Check access to those files from the package documentation.
An upstream link alone is insufficient for this release process.
See [OpenJDK licensing, section 3](https://openjdk.org/legal/gplv2+ce.html).
Do not publish until these checks pass.

Before shipping the first SDK and templates with `--use-bundled-jre`,
publish and verify a Temurin 21 package for every supported build host.
The SDK resolves the latest available stable `21.*` package on a fresh
restore. A new Temurin 21 build needs no SDK or template change. After packing all hosts and sources, run
`python3 eng/release.py`, `python3 tests/jre-release.py` and
`python3 tests/runtime.py`. CI exercises the restored launcher on Linux,
Windows and macOS. The runtime test uses an isolated package cache.

## Publishing a JRE version

After the checks above, use an annotated `jre-v<version>` tag on the reviewed
commit. The version must match `jre.json`. Pushing that tag triggers
[release-jre](.github/workflows/release-jre.yml). Manual dispatch also
requires the matching tag. Configure the repository's `release` environment
to allow these tags, require redistribution approval and provide `NUGET_API_KEY`.
The first approval allows transferring the JREs and sources through GitHub
Actions artifacts. Anyone who can read the repository and sign in may download
those artifacts. The publish job also uses this protected environment.

The workflow verifies the packages on Linux, Windows and macOS, then uses the
same artifacts for publication. The GitHub Release includes one `.nupkg` per
host and the original `.tar.gz` for each distinct Temurin release in use.
Each distinct temurin-build revision also has its own source archive.
After checking the attached files, the job pushes only the JRE packages to
`https://dotkt.utatane.dev/nuget/index.json`.

For a local preflight, run `python3 eng/release.py`
(Python 3.11+) after packing the runtimes and sources at the same commit.
This checks the manifest, package identities, commit and source hashes.

If the feed push stops partway through, rerun the failed publish job within
the 30-day release artifact retention window. The job checks the release files
byte for byte and skips duplicate NuGet versions. A fresh build can change
package bytes. Investigate any mismatch or incomplete draft before retrying.
Keep the GitHub Release intact after any feed push. Do not overwrite published files.

The JRE workflow uses the DotKt production feed directly. Each push, including
a duplicate, requires a byte-identical download from the public feed.

Before reporting a release complete, confirm the tag commit, successful jobs,
all GitHub Release assets and all public feed checks. Smoke-test both templates
with `--use-bundled-jre` in empty package caches and no system Java. Restore
the JRE exclusively from the public feed. Before the first supporting SDK is
public, supply the candidate DotKt packages from a separate feed containing
only the five DotKt packages. Once available, use public packages throughout.
Check that `obj/project.assets.json` resolves the host JRE to the published
version. Build with `--no-restore` and run the outputs.
