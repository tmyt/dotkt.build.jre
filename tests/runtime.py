"""Restore this host's candidate in a fresh cache and run its Java launcher."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
manifest = json.loads((ROOT / "eng/jre.json").read_text())
version = manifest["version"]
feed = ROOT / "build/jre" / version / "packages"
with tempfile.TemporaryDirectory(dir=ROOT / "build") as tmp:
    work = Path(tmp)
    (work / "Probe.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup>
  <ItemGroup>
    <PackageReference Include="DotKt.Build.Jre.$(NETCoreSdkPortableRuntimeIdentifier)"
                      Version="[21.*,22.0.0)" PrivateAssets="all" ExcludeAssets="all" />
  </ItemGroup>
</Project>""")
    cache = work / "cache"
    subprocess.run(["dotnet", "restore", "--source", feed, "--packages", cache], cwd=work, check=True)
    assets = json.loads((work / "obj/project.assets.json").read_text())
    (identity,) = [item for item in assets["libraries"] if item.startswith("DotKt.Build.Jre.")]
    name, resolved = identity.split("/")
    host = name.removeprefix("DotKt.Build.Jre.")
    assert resolved == version and host in manifest["platforms"], identity
    home = cache / name.lower() / version / "jre"
    for file in ("release", "NOTICE", "legal/java.base/LICENSE"):
        assert (home / file).stat().st_size, file
    java = home / "bin" / ("java.exe" if os.name == "nt" else "java")
    if os.name != "nt":
        java.chmod(java.stat().st_mode | 0o100)
    result = subprocess.check_output([java, "-version"], stderr=subprocess.STDOUT, text=True)
    print(identity, result)
    assert manifest["platforms"][host]["openjdkVersion"] in result, result
