# Pulsar Flare 0.7.7 for Linux ARM64

Pulsar packaged a local build of NVIDIA Flare with additional attribution and source information. The image contains no model weights.
The [catalog policy](CONTRIBUTIONS.md#catalog-admission) checks the exact published image identity below.
Review [installation requirements](OPERATIONS.md#review-a-flare-installation) before serving a model.

[Third-party notices](../THIRD_PARTY_NOTICES.md)

## Image identity

[Public GHCR package](https://github.com/users/luisefigueroa/packages/container/package/pulsar-flare)

| Object | Identifier |
| --- | --- |
| Image repository | `ghcr.io/luisefigueroa/pulsar-flare` |
| Edition | `0.7.7-pulsar.1-arm64` |
| Platform | `linux/arm64` |
| Image manifest | `sha256:fce380424023efcd302023fef581f6528be429ccde767609f6ac9cea06d97b6c` |
| Image configuration | `sha256:a2f8876a18e09f5d6ec2fd1f93f6db153f72dea079c562cd61c8b0fc2ed603d7` |
| Parent manifest | `sha256:ee6acbb6936202e8fa75951e580d23c32e6f9b26f27a348ea907a86b5d1b6202` |
| Flare executable | `sha256:f31e5900389fb56406180ea8d7404d6047d497a09b468310ba7b9e7c119fe59f` |

## Source and changes

NVIDIA, its affiliates and Flare community contributors developed [Flare v0.7.7](https://github.com/NVIDIA/hyperflare-inference/tree/7af47681272586bf3d106b432e8cfc7f54444a2a).
The retained build record identifies the [upstream Dockerfile](https://github.com/NVIDIA/hyperflare-inference/blob/7af47681272586bf3d106b432e8cfc7f54444a2a/Dockerfile) and records no source patches.
The recorded `--version` output from the parent executable is `flare 0.0.0`. Use the exact manifest digest to identify this build.

| Build input | Digest |
| --- | --- |
| Debian trixie-slim index | `sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747` |
| Debian Linux ARM64 manifest | `sha256:ce37a7687975666b0c8a9df65d81d466f03c8bc7296f4e1d36ecc5e4a592e0e7` |
| Rust 1.94.1 slim-trixie builder input | `sha256:cf09adf8c3ebaba10779e5c23ff7fe4df4cccdab8a91f199b0c142c53fef3e1a` |
| Additional documentation layer | `sha256:a5762d7d9ebab9657caf57dd80785bb19c0db1f7144fe3fc3ef8333b6d6c3e60` |

Pulsar retained all six parent layers and added one documentation layer, two labels, creation metadata and a history entry.
The runtime settings and executable bytes remain unchanged. Two packaging runs reproduced the same manifest from the retained parent.
This check did not rebuild the executable from source.

## Notices and source access

Open `/usr/share/doc/pulsar-flare/` inside the image for the licenses, notices, source directions, inventories and file checksums.
See the [Flare license](https://github.com/NVIDIA/hyperflare-inference/blob/7af47681272586bf3d106b432e8cfc7f54444a2a/LICENSE), [attribution](https://github.com/NVIDIA/hyperflare-inference/blob/7af47681272586bf3d106b432e8cfc7f54444a2a/NOTICE) and [native dependency notices](https://github.com/NVIDIA/hyperflare-inference/blob/7af47681272586bf3d106b432e8cfc7f54444a2a/THIRD_PARTY_NOTICES.md).
Credits include the Flare, tinymp4, PyTorch, OpenIB, Rust, Debian and libjpeg-turbo contributors and the Independent JPEG Group.
The upstream notice credits FlashInfer RoCE work, including `local-inference-lab/flashinfer#349` and `local-inference-lab/flashinfer#354`.
It also credits vLLM for sampler work. Some inventories cover build tools and other platforms.

The [option-ext 0.2.0 source](https://crates.io/api/v1/crates/option-ext/0.2.0/download) corresponds to the unmodified MPL component.
Its SHA-256 is `04744f49eae99ab78e0d5c0b603ab218f515ea8cfe5a456d7629ad883a3b6e7d`.
See `third_party/rust/packages.json` in the documentation directory for dependency locations.

## Debian sources on GitHub

The prepared ZIP covers 58 source package versions for all 83 installed Debian packages.
Download the ZIP and its checksum from the [source release](https://github.com/luisefigueroa/pulsar-inference-stack/releases/tag/flare-0.7.7-pulsar.1-arm64).

```text
https://github.com/luisefigueroa/pulsar-inference-stack/releases/download/flare-0.7.7-pulsar.1-arm64/debian-sources.zip
```

Its SHA-256 is `c7b53910465841d7912f9b484c5e448c5bdb141d33e1508509248d1b5318b2df`.
The archive maps binary packages to sources in `coverage.json`, including Berkeley DB and PAM.
The ZIP includes source descriptors, packaging changes and build rules.
Verify the ZIP digest before extraction. Run `sha256sum -c SHA256SUMS` in the extracted directory.

## Debian sources on GHCR

The source tag is `ghcr.io/luisefigueroa/pulsar-flare:0.7.7-pulsar.1-arm64-sources`.
This separate artifact contains `debian-sources.zip` and its `SHA256SUMS` file. A runtime pull does not fetch these files.
Use [ORAS](https://oras.land/docs/commands/oras_pull/) in an empty directory to retrieve the exact source manifest.

```sh
oras pull ghcr.io/luisefigueroa/pulsar-flare@sha256:6ebed57d6f8da4a9b219abc10f43e931f2dd70073744d2c3bbecda64ab9ae2bb
sha256sum -c SHA256SUMS
```

Compare the ZIP digest with the value above. Unpack the verified ZIP in another empty directory.
Run `sha256sum -c SHA256SUMS` there to check its contents.
