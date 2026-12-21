# Pulsar Flare 0.7.4 for Linux ARM64

Pulsar packaged a local build of NVIDIA Flare with additional attribution and source information. The image contains no model weights.
Image distribution does not establish catalog eligibility, service readiness or model qualification.

[Third-party notices](../THIRD_PARTY_NOTICES.md)

## Image identity

| Object | Identifier |
| --- | --- |
| Intended repository | `ghcr.io/luisefigueroa/pulsar-flare` |
| Edition | `0.7.4-pulsar.1-arm64` |
| Platform | `linux/arm64` |
| Image manifest | `sha256:6abe3c591dd89b3a56ce0fa95005e7e2a43ffff8c6cfd4515bdb5f6522cd17ce` |
| Image configuration | `sha256:ec644483bb19693977af8b938b8fed42e4b50b3d9dadd3bebe0ac5436e086918` |
| Parent manifest | `sha256:bd3bd9b6784e32013de241ade355f104a8b4fb10fa26ec50a91c47592bc9b2fb` |
| Flare executable | `sha256:680ca5025b8b5919c3862909972b5542fa8bea1e667029f2c03675e78bb1aa04` |

## Source and changes

NVIDIA Corporation and affiliates and Flare community contributors developed [Flare v0.7.4](https://github.com/NVIDIA/hyperflare-inference/tree/1204b6d1e03941487feb877e937a622cb47aea5b).
The parent used the [upstream Dockerfile](https://github.com/NVIDIA/hyperflare-inference/blob/1204b6d1e03941487feb877e937a622cb47aea5b/Dockerfile) without a source patch.
The runtime reports `flare 0.0.0`. Use the exact manifest digest to identify this build.

| Build input | Digest |
| --- | --- |
| Debian trixie-slim index | `sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0` |
| Debian Linux ARM64 manifest | `sha256:65d15c0ac2dd6639a130a05ffaf36b9d60697ef8d07125d79aecaaa9871bc97b` |
| Rust 1.94.1 slim-trixie builder input | `sha256:cf09adf8c3ebaba10779e5c23ff7fe4df4cccdab8a91f199b0c142c53fef3e1a` |
| Additional documentation layer | `sha256:85a8a5a8936f29d70c1f9532ddad0ffbeea34b9bda4567e2a18f885b552e71da` |

Pulsar retained all six parent layers and added one documentation layer, two labels, creation metadata and a history entry.
The runtime settings and executable bytes remain unchanged. Two packaging runs reproduced the same manifest from the retained parent.
This check did not rebuild the executable from source.

## Notices and source access

Open `/usr/share/doc/pulsar-flare/` inside the image for the licenses, notices, source directions, inventories and file checksums.
See the [Flare license](https://github.com/NVIDIA/hyperflare-inference/blob/1204b6d1e03941487feb877e937a622cb47aea5b/LICENSE), [attribution](https://github.com/NVIDIA/hyperflare-inference/blob/1204b6d1e03941487feb877e937a622cb47aea5b/NOTICE) and [native dependency notices](https://github.com/NVIDIA/hyperflare-inference/blob/1204b6d1e03941487feb877e937a622cb47aea5b/THIRD_PARTY_NOTICES.md).
Credits include the Flare, PyTorch, OpenIB, Rust, Debian and libjpeg-turbo contributors and the Independent JPEG Group.
The included materials preserve FlashInfer and other upstream preparation credits. Some inventories also cover build tools and other platforms.

The [Debian source archive](https://github.com/luisefigueroa/pulsar-inference-stack/releases/download/flare-0.7.4-pulsar.1-arm64/debian-sources.zip) contains the 58 source package versions corresponding to the 83 installed Debian packages.
Its SHA-256 is `64dd12c7c4cd0900475df46fb41be03d64a2dc9176ad411906e4acc1743869e3`.
See `coverage.json` for the binary and source mapping, including Berkeley DB and PAM.
The ZIP includes source descriptors, packaging changes and build rules. Verify the file list against `SHA256SUMS`.
The [option-ext 0.2.0 source](https://crates.io/api/v1/crates/option-ext/0.2.0/download) corresponds to the unmodified MPL component.
Its SHA-256 is `04744f49eae99ab78e0d5c0b603ab218f515ea8cfe5a456d7629ad883a3b6e7d`.
See `third_party/rust/packages.json` in the documentation directory for dependency locations.

## Additional Debian source copy

The planned source tag is `ghcr.io/luisefigueroa/pulsar-flare:0.7.4-pulsar.1-arm64-sources`.
This separate artifact contains `debian-sources.zip` and its `SHA256SUMS` file. A runtime pull does not fetch these files.
After publication, use [ORAS](https://oras.land/docs/commands/oras_pull/) in an empty directory to retrieve the exact source manifest.

```sh
oras pull ghcr.io/luisefigueroa/pulsar-flare@sha256:26c304ce803e7ddfefe11ceaf60625ae24bde046bf6afa92b1a7e571a5952ad6
sha256sum -c SHA256SUMS
```

Compare the ZIP digest with the published value above. Unpack the verified ZIP in another empty directory.
Run `sha256sum -c SHA256SUMS` there to check its contents.
