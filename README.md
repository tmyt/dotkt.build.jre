# DotKt.Build.Jre

This repository packages Eclipse Temurin 21 for the [DotKt](https://github.com/tmyt/dotkt)
compiler. It follows Temurin releases independently of DotKt. Each package
contains a single build host's JRE under `jre/`. Supported hosts are Windows,
macOS, Linux and Linux with musl, each on x64 and Arm64.

With DotKt 0.9.43 or later, add `--use-bundled-jre` to `dotnet new dotkt-cli`
or `dotnet new dotkt-mpp`. In an existing DotKt project, set
`DotKtUseBundledJre` to `true`. A nonempty `DotKtJavaHome` takes precedence.
The DotKt SDK selects `DotKt.Build.Jre.<host-rid>` from the
[DotKt feed](https://dotkt.utatane.dev/nuget/index.json). It tracks stable 21.x
releases. Use `dotnet restore --force-evaluate` outside locked mode to refresh
the resolved version. Keep a separate lock file for each build host RID.

See the [package documentation](eng/README.md) for runtime licenses and source
archives. The [maintenance guide](MAINTAINING.md) covers packaging, testing,
redistribution checks and the independent release workflow.
