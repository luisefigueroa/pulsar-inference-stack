# Upstream vLLM `qwen4` image, index 63a160da: provenance and credits

The Qwen4-35B-A3B-FP8 catalog spec uses an upstream vLLM image directly. It
does not reference a Pulsar image overlay. Credit for the serving runtime and
image belongs to the **vLLM Team and contributors**, including the authors of
the Qwen4 MoE model support, and to the authors of its bundled components.

Return to [all third-party notices and image records](../THIRD_PARTY_NOTICES.md).

## Catalog image

- Repository: `docker.io/vllm/vllm-openai`
- Recorded upstream tag: `qwen4`
- Catalog manifest index: `sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286`
- Linux/arm64 child manifest: `sha256:d835af2c76ac370346ada7d8e8e61152fbf0a401b03f7732be3039fb49951d67`
  (41 layers, 11,006,086,525 bytes)
- Linux/arm64 configuration: `sha256:b20a53a612d55298b1c4fe27af64c9e41216928120adce6166129fbd0cfb56a2`
- Catalog spec: [76de8870771b…](../releases/76de8870771b86831adb9905bf6592a9dfd90192b0ed0046e81020b545b2bcaa.json)
  for a 1,048,576-token context on one node

The spec pins the multi-platform index. The arm64 manifest identifies the
platform image selected for DGX Spark; these are different objects and digests.
The tag is a readable label, while the digests identify the recorded artifacts.

The tag `qwen4` is mutable and names no release. Upstream can move or remove
it, and can remove the pinned index. No Pulsar copy of this image exists, so
the spec can be started only while the upstream registry keeps this index, or
from a copy that a node already holds.

## Upstream source and components

The arm64 configuration was created on 2026-12-03 at 12:38Z. Its labels give
the build commit `f247de72ba79b767ef778ec3b8ae042f77f56c13`, the build
pipeline `release` and the source repository `vllm-project/vllm`. **That
commit is not in `vllm-project/vllm`**: the repository returned no commit for
it on 2026-12-04 and on 2026-12-06. The image's exact source therefore cannot
be read, and this record does not establish it.

Upstream published the Qwen4 MoE model support as
[vLLM pull request 71659](https://github.com/vllm-project/vllm/pull/71659),
"[Model] Add Qwen4 MoE". It merged into `main` on 2026-12-04 at 17:23Z as
commit [`937ab3837e9b19af5e79681c800e3c2edd3920e5`](https://github.com/vllm-project/vllm/commit/937ab3837e9b19af5e79681c800e3c2edd3920e5),
after the image was built. Whether the image holds exactly that code is not
established: its build commit cannot be read. The image serves the
`qwen4_moe` architecture and provides the `qwen4` tool-call and reasoning
parsers that the spec names, as that pull request does. On 2026-12-06 no vLLM
release contained the support; the newest release was `v0.34.0`. The spec
needs this image because no release has the `qwen4_moe` architecture.

The configuration sets `CUDA_VERSION=13.2.1`,
`TORCH_CUDA_ARCH_LIST=7.5 8.0 8.6 8.9 9.0 10.0 11.0 12.0` and
`VLLM_BUILD_PIPELINE=release`, and its history records Ubuntu 24.04 ancestry.
The build prebuilds FlashInfer kernels and links `vllm-rs`, the Rust
frontend. Credit also belongs to **NVIDIA**, **Ubuntu and Debian
contributors**, and the authors of bundled Python packages and native
libraries. No Pulsar patch series is recorded for this catalog image.

## Licenses and verification limits

vLLM uses [Apache-2.0](https://github.com/vllm-project/vllm/blob/937ab3837e9b19af5e79681c800e3c2edd3920e5/LICENSE).
Other bundled components retain their own licenses and notices, including
NVIDIA's container and CUDA terms. The separately acquired Qwen4-35B-A3B-FP8
weights retain their publisher's terms (Apache-2.0 at model commit
`7e689cc8aa1658cac9c3186dacd502852f312385`).

On 2026-12-04 and again on 2026-12-06, registry metadata confirmed the catalog
index, its arm64 child and the build labels; on 2026-12-06 the tag `qwen4`
still resolved to the catalog index and the arm64 configuration identity was
read. On 2026-12-04, Stack's image stage step pulled the spec's pinned image
reference onto the serving node, and the spec's baseline run was served from
it.
This check did not inspect packaged license files or rebuild the image. The
image's build source and the exact lower NVIDIA base-image manifest are not
established by this record.
