# Third-party notices

Pulsar builds on work by upstream projects, image publishers, and individual
contributors. This is the entry point for their attribution, source provenance,
and license notices. The [Pulsar source license](LICENSE) is separate from the
licenses of those components and of model weights.

## Serving images

The seven catalog specs at Stack commit
`aaf343ed71eab43194eb8d57f794ee08cc654fbb`, the MiniMax spec
`949f8d185c94…`, the two Inkling-2-Mini specs `369d30ce8d6b…` and
`3f30050631c3…` and the Qwen4-35B-A3B-FP8 spec `76de8870771b…` reference
eight distinct images.
The pages below identify the exact image, its upstream base and sources, and
the patches carried by Pulsar. The two DeepSeek specs share one image record,
and so do the two Nemotron 3.5 Super VL specs and the two Inkling-2-Mini specs.

| Catalog model | Image and provenance | Main upstream credits |
| --- | --- | --- |
| NVIDIA Nemotron 3.5 Lightning | [Official vLLM 0.29.0 image](docs/IMAGE_PROVENANCE_VLLM_0_29.md), index `c29147676055…` | vLLM Team and contributors; NVIDIA; bundled dependency authors |
| NVIDIA Nemotron 3.5 Super VL | [Official vLLM 0.32.0 image](docs/IMAGE_PROVENANCE_VLLM_0_32.md), index `befccf0e7e40…` | vLLM Team and contributors; NVIDIA; bundled dependency authors |
| DeepSeek V4.1 Flash 1017 | [Pulsar DeepSeek image](docs/IMAGE_PROVENANCE_DEEPSEEK_V4_1_FLASH.md), manifest `b0a66ba6b276…` | vLLM contributors; Tech2Wild/Kai; FlashInfer; NVIDIA CUTLASS and CCCL; spdlog |
| MiMo V2.6 Flash RL | [Pulsar MiMo image](docs/IMAGE_PROVENANCE_MIMO_V2_6_FLASH.md), manifest `4c87d448318a…` | vLLM contributors; ScitiX InstantTensor; NVIDIA; bundled dependency authors |
| GLM 5.3 Flash NVFP4 | [Pulsar GLM image](docs/IMAGE_PROVENANCE_GLM_5_3_FLASH.md), manifest `7ffa2e55ce2e…` | vLLM contributors; FlashInfer; NVIDIA; bundled dependency authors |
| MiniMax M3.1 Flash | [Pulsar MiniMax image](docs/IMAGE_PROVENANCE_MINIMAX_M3_1_FLASH.md), manifest `268b14f1473e…` | vLLM contributors and the MiniMax-M3.1-Flash model support (#64111); NVIDIA; bundled dependency authors |
| Inkling-2-Mini | [Official vLLM nightly image of commit 647a7686](docs/IMAGE_PROVENANCE_VLLM_NIGHTLY_647A7686.md), index `7a46a81f0539…` | vLLM Team and contributors, including the Inkling 2 Mini model support (#69028); NVIDIA; bundled dependency authors |
| Qwen4-35B-A3B-FP8 | [Upstream vLLM `qwen4` image](docs/IMAGE_PROVENANCE_VLLM_QWEN4_63A160DA.md), index `63a160daa7b2…` | vLLM Team and contributors, including the Qwen4 MoE model support (#71659); NVIDIA; bundled dependency authors |

The abbreviated digests in this table are navigation aids. Use the complete
identities in the linked records and specs. Registry manifest and configuration
metadata were checked on 2026-10-21, on 2026-11-11 for the vLLM 0.32.0
image, on 2026-11-16 for the MiniMax image, on 2026-11-23 for the vLLM nightly image, and on 2026-12-06 for the vLLM `qwen4` image. Build and patch details also use retained build records; the individual
pages state the limits of that evidence.

All eight images use vLLM and include software from other projects. Credit also
belongs to NVIDIA for CUDA, to Ubuntu and Debian contributors for system
components, and to the authors of PyTorch, Transformers, Triton, FlashInfer,
and their dependencies where included. Each component retains its own license
and notices. These selected credits are not an exhaustive dependency inventory
or an independent audit of every image's license files.

The repository's [optional Dockerfile](Dockerfile) accepts a caller-selected,
digest-pinned base. It does not define an additional fixed catalog image;
attribution for a resulting image depends on the base and changes actually used.

## Standalone serving images

The [Pulsar Flare Linux ARM64 image](docs/IMAGE_PROVENANCE_FLARE_0_7_4.md) uses manifest
`sha256:6abe3c591dd89b3a56ce0fa95005e7e2a43ffff8c6cfd4515bdb5f6522cd17ce`.
NVIDIA and community contributors developed Flare. Pulsar added image notices and source directions.
This standalone packaging record does not add a catalog entry.

The [Pulsar Flare 0.7.7 Linux ARM64 packaging record](docs/IMAGE_PROVENANCE_FLARE_0_7_7.md) covers manifest
`sha256:fce380424023efcd302023fef581f6528be429ccde767609f6ac9cea06d97b6c`.
It identifies the notices and matching Debian sources. This record does not announce image availability or catalog admission.

## Model weights

Model checkpoints are obtained separately from the publisher and are not
redistributed in this repository. The spec records the model repository and
exact commit, including any separately required draft-model snapshot. Consult
the model card and license at that revision for the publisher's terms and
attribution. Image provenance does not replace model provenance.

## Gum

This repository redistributes an unmodified Linux ARM64 executable from
[Charmbracelet Gum v0.17.0](https://github.com/charmbracelet/gum/releases/tag/v0.17.0).

Copyright (c) 2022-2024 Charmbracelet, Inc

Gum is distributed under the MIT License. The complete upstream copyright and
permission notice is included at [`third_party/gum/LICENSE`](third_party/gum/LICENSE).

Vendored artifact provenance and checksums are recorded in
[`third_party/gum/VERSION`](third_party/gum/VERSION). Gum is used only by the
optional guided terminal UI; all core launch and validation paths remain Bash
scripts and work without it.

## Maintaining these records

When a contribution introduces or changes an image or carries upstream code,
update this index and the relevant provenance record. Include the exact image
and base digests, source repository and commit, upstream PRs and contributors,
what was changed or omitted, and applicable license and notice locations.
Distinguish upstream work from local adaptations. Identify missing evidence
explicitly and retain records for previously documented image digests.

Keep build credentials, machine identities, private paths, and raw diagnostics
out of public records. A compact public summary is sufficient; private tooling
is not required to propose one. See [Contributing](CONTRIBUTING.md).
