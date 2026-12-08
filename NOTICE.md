# Third-party provenance

Cassini Live is licensed under AGPL-3.0-or-later, like Cassini.

The Talk transport in `cassini_live/talk/client.py`, `types.py`, `audio_stream.py`
and `constants.py` is adapted from [nextcloud/live_transcription](https://github.com/nextcloud/live_transcription),
revision `517ddadc95c7c93974891731e56af8b8ecdd5464` (version 2.1.3).
Copyright 2025 Nextcloud GmbH and Nextcloud contributors. Original SPDX notices
are retained. Changes: package imports, speech-engine adapter, discovered HPB URL,
Cassini secret/name, bounded queues, transcript timeout logging, flush ordering,
reconnect teardown/session preservation, inactive video negotiation, and ICE
configuration without implicit STUN, and bounded audio-track admission.
Translation hooks remain inert for compatibility with the transport; translation
is neither advertised nor connected to any provider.

Whistle's Python wrapper and native engine are supplied by
[`cactus-needle==3.2.0`](https://github.com/cactus-compute/needle), Apache-2.0.
The wrapper selects native engine version 3.3.0. The build pins the model and
engine revisions and verifies their mirrored files in `scripts/prepare_model.py`.
The image includes a manifest with their revisions and SHA-256 checksums. Model weights come from
[Cactus-Compute/whistle](https://huggingface.co/Cactus-Compute/whistle), Apache-2.0.

The optional Nemotron engines run on
[`sherpa-onnx==2.0.1`](https://github.com/k2-fsa/sherpa-onnx) and its
`sherpa-onnx-core` wheel, Apache-2.0 (`LICENSES/Apache-2.0.txt`). The core wheel
bundles its own copy of ONNX Runtime (`libonnxruntime.so` 1.28.2, MIT). The
manylinux wheels also vendor alsa-lib 1.2.12 (`sherpa_onnx.libs/libasound-*.so.2.0.0`),
LGPL-2.1-or-later (`LICENSES/LGPL-2.1.txt`); its source is at
<https://github.com/alsa-project/alsa-lib/releases/tag/v1.2.12>. The sherpa-onnx
extension links it dynamically, so it is loaded with the engine; Cassini Live does
not modify it and never opens an audio device.

The Nemotron model weights are **not** in the image. They are downloaded only when
an administrator chooses a Nemotron engine, from Cassini's mirror at https://dist.gocassini.com
(Zstandard-compressed model files: Cassini's conv-fp32 int8 ONNX exports of the encoders
from NVIDIA's `.nemo` checkpoints, paired with the `decoder.int8.onnx`, `joiner.int8.onnx`
and `tokens.txt` files of the k2-fsa/sherpa-onnx `asr-models` release archives named below),
into the app's persistent storage. Each decompressed file is checked against the SHA-256
below, and the license text (and notice) is stored next to it.

* **Nemotron English** (`nemotron-speech-streaming-en-0.6b-int8-v2`):
  [nvidia/nemotron-speech-streaming-en-0.6b](https://huggingface.co/nvidia/nemotron-speech-streaming-en-0.6b)
  (revision `ebe59e5a817142986528bbbee5dba8db7b38ed50`, encoder exported and int8-quantized
  by Cassini with depthwise and subsampling convolutions kept in fp32; decoder, joiner and
  tokens from `sherpa-onnx-nemotron-speech-streaming-en-0.6b-560ms-int8-2026-04-25.tar.bz2`).
  NVIDIA Open Model License (version of 2025-10-24,
  `LICENSES/NVIDIA-Open-Model-License.txt`), shown with its full text on the
  settings page. Notice: "Licensed by NVIDIA Corporation under the NVIDIA Open Model
  License" (`LICENSES/NVIDIA-Open-Model-License-NOTICE.txt`).
  * `encoder.int8.onnx` `bf223b98e59faae4c3871663de130039c2273dd82da1ac81eb6a093ee66cbfc0`
  * `decoder.int8.onnx` `0be9702c2f427a2b6bb241d298e0d3836a558de1f5b9fd3018f1cce6e2b3fa98`
  * `joiner.int8.onnx` `a35eac38a22ebceb04d230ed7afe0d68f446ba6914a036b97f14fece95967e23`
  * `tokens.txt` `dc0b4584ab2e4ddbf888425c076c61b736e7356a015250db7d307e6f1a8188ff`
* **Nemotron Multilingual** (`nemotron-3.5-asr-streaming-0.6b-int8-v2`):
  [nvidia/nemotron-3.5-asr-streaming-0.6b](https://huggingface.co/nvidia/nemotron-3.5-asr-streaming-0.6b)
  (revision `ea30d66debe3740a08b573244286791d423d6b3e`, encoder exported and int8-quantized
  by Cassini with depthwise and subsampling convolutions kept in fp32; decoder, joiner and
  tokens from `sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-560ms-int8-2026-06-11.tar.bz2`).
  OpenMDW-1.1 (`LICENSES/OpenMDW-1.1.txt`). Origin notice: "nvidia/nemotron-3.5-asr-streaming-0.6b
  by NVIDIA Corporation, exported to ONNX by the k2-fsa/sherpa-onnx project. Licensed
  under OpenMDW-1.1."
  * `encoder.int8.onnx` `2ba9902fff5bbe4a792fcbbcc12a1858ae8969c654feb89205a36531d60e05a6`
  * `decoder.int8.onnx` `19f9c98fc6d0a2c33a65a43b36fdb2e914c26c0aa9764be3aebc502a1e982fb0`
  * `joiner.int8.onnx` `4101c7c679a0bc30483794b27a059e34e79232aa2068d78d51231a22c8b0d7ce`
  * `tokens.txt` `729cc103155bafa785f9cd45746cd41cabe97eab7182fc04d594129587958f8a`
* **Cohere Transcribe 2 Nano** (`cohere-transcribe-2.0-nano-q4_k`):
  [CohereLabs/cohere-transcribe-2.0-nano](https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano)
  (revision `5c711e69110b7a9759876fe2e1ad4d831ab7bdc8`, converted to 4-bit `Q4_K` GGUF in
  [cstr/cohere-transcribe-2.0-nano-GGUF](https://huggingface.co/cstr/cohere-transcribe-2.0-nano-GGUF)
  at revision `9a191d6b52e9f34aeb69411cb801c0ec4931f857`).
  Apache-2.0 (`LICENSES/Apache-2.0.txt`). Downloaded on demand as a seekable `.zst` object
  from https://dist.gocassini.com when selected and verified against its pinned SHA-256:
  * `cohere-transcribe-2-nano-q4_k.gguf` `8371a9b6f043166d2775094de78bf070f949959abb5739be247c5300b8deb3b6`

The optional Cohere Transcribe 2 Nano engine runs on the native C++/ggml `cohere_v2`
library from [CrispStrobe/CrispASR](https://github.com/CrispStrobe/CrispASR) `v0.8.57`
(`LICENSES/CrispASR-MIT.txt`), pinned and checksum-verified in `scripts/prepare_crispasr.py`.
Its extracted directory retains `THIRD_PARTY_NOTICES.txt` for ggml (MIT), BLAS / OpenBLAS
and Xiph components (BSD-3-Clause), and the unmodified GNU OpenMP runtime `libgomp.so.1`
(GPL-3.0-or-later with GCC Runtime Library Exception 3.1; source from `gcc-12` at
<https://gcc.gnu.org/>).

These model licenses are separate from Cassini Live's AGPL-3.0-or-later. The pins
live in `cassini_live/catalog.py`.

HaRP's FRP client comes from Nextcloud/HaRP revision
`e28dcb5872267a20af101f882778527523aa6849`, version 0.61.1, Apache-2.0.

The Cassini orbit icon comes from the sibling `gocassini` repository (AGPL-3.0).

Speech gating uses [Silero VAD v6.3](https://github.com/snakers4/silero-vad/releases/tag/v6.3),
MIT, revision `63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01`. The model is pinned
and checksum-verified in `scripts/prepare_vad.py`; its notice is in
`LICENSES/silero-vad.txt`. The NumPy state/context adapter follows upstream's
ONNX input contract. ONNX Runtime supplies CPU inference (MIT).

The bundled capacity fixture is an excerpt of John F. Kennedy's 1961 inaugural
address (public-domain US federal government material); see
`cassini_live/fixtures/README.md`. Synthetic backgrounds are generated locally.
