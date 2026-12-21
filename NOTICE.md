# Third-party notices

Shot Library is free software, Copyright (C) 2026 Nikita Kolesov, licensed under the GNU General Public License, version 3 or (at your option) any later version. The full text is in [`LICENSE`](LICENSE). The GPL covers Shot Library's own code, its texts and the data files in `rules/`. The parts listed below keep their own licenses.

Shot Library is an independent project. It is not affiliated with, sponsored or endorsed by Adobe, Anthropic, Apple, Artlist, Figma, Google, Hugging Face, Internet Archive, Moving Image Archive, NASA, Pinterest, ShotDeck, Vimeo, Wikimedia, YouTube or any other company or site named in this repository. Their names and trademarks belong to their holders. Adobe, After Effects and Premiere Pro are either registered trademarks or trademarks of Adobe in the United States and/or other countries.

## In this repository

### Geist Mono font: SIL Open Font License 1.1

- Files: `web/fonts/GeistMono-Regular.ttf` and `web/fonts/GeistMono-Medium.ttf`, version 1.401, unchanged.
- Source: https://github.com/vercel/geist-font, Copyright 2024 The Geist Project Authors (the copyright line in the font files).
- License: OFL 1.1. Its text sits next to the fonts in `web/fonts/OFL.txt`, as the OFL requires, and is repeated below. The OFL lets the fonts ship with software under any license. The GPL doesn't apply to them.

### TransNetV2 weights: MIT

- File: `pipeline/weights/transnetv2.onnx`, SHA-256 `78b4252cec6baafad1e11a712188fd8e55cec22bb2b66c61deb777ee0fec744c`.
- Source: TransNet V2 by Tomáš Souček and Jakub Lokoč, https://github.com/soCzech/TransNetV2, Copyright (c) 2020 Tomáš Souček.
- Changes: the file is a conversion. The authors' TensorFlow weights (commit `85cef72af9a916bdfd7cc94a670c9cdfbf12d1ed`) were loaded into Shot Library's PyTorch version of the network (`pipeline/transnet.py`) and exported to ONNX. Its outputs match the authors' model. The weights stay under the MIT License.
- License: MIT. The text is in `pipeline/weights/LICENSE.txt` and below.
- `pipeline/transnet.py` and `pipeline/transnet_onnx.py` were written from the paper and the authors' MIT-licensed code without copying it. They are part of Shot Library, under the GPL.

### Pictures in `docs/images`

The screenshots show Shot Library with films from the Internet Archive: old films from the Prelinger Archives and NASA footage, each listed on its page as public domain or CC0. The GPL doesn't cover the film frames. The chat with Claude is an example made for the README.

## Installed during setup, not in this repository

Shot Library doesn't redistribute these. Setup gets each one from its publisher.

### SigLIP 2 models: Apache License 2.0

- `google/siglip2-so400m-patch16-256` and `google/siglip2-base-patch16-256` on Hugging Face, by Google. Paper: Tschannen et al., "SigLIP 2: Multilingual Vision-Language Encoders with Improved Semantic Understanding, Localization, and Dense Features", 2025.
- `tools.models` downloads them at pinned revisions, checks every file against its SHA-256, converts the models to ONNX and builds the tokenizer tables in your data folder. Their model cards give the license as Apache 2.0 (https://www.apache.org/licenses/LICENSE-2.0). If you pass these files or files made from them to someone else, give them that license too and say that the files were changed.

### Whisper large-v3-turbo model: MIT

- `ggml-large-v3-turbo.bin` in the `ggerganov/whisper.cpp` repository on Hugging Face: OpenAI's Whisper large-v3-turbo weights in the format of whisper.cpp. Only the optional speech step uses them.
- `uv run python -m tools.models speech` downloads it at a pinned revision into your data folder and checks it against its SHA-256. Its model card gives the license as MIT, whose terms are in the MIT License text below.

### Qwen3.5-4B model: Apache License 2.0

- `Qwen/Qwen3.5-4B` on Hugging Face, by Alibaba Cloud (Qwen). Only the optional shot descriptions step uses it.
- `uv run python -m tools.models captions` downloads it at a pinned revision, checks every file against its SHA-256 and converts it on this Mac into a smaller MLX model in your data folder. Its model card and license file give the license as Apache 2.0 (https://www.apache.org/licenses/LICENSE-2.0). If you pass these files or files made from them to someone else, give them that license too and say that the files were changed.

### Python packages

`uv sync --locked` installs the exact versions in `uv.lock` from PyPI. Each package keeps its own license, which comes with it in `.venv`. As the packages' metadata states them:

| License | Packages |
|---|---|
| MIT | annotated-doc, annotated-types, anyio, charset-normalizer, fastapi, filelock, h11, llguidance, markdown-it-py, mdurl, miniaudio, mlx, mlx-audio, mlx-metal, mlx-vlm, onnxruntime, platformdirs, pydantic, pydantic-core, pyobjc-core, pyobjc-framework-cocoa, pyobjc-framework-coreml, pyobjc-framework-quartz, pyobjc-framework-vision, pyyaml, rich, setuptools, sounddevice, truststore, typer, typing-inspection, urllib3 |
| MIT-CMU | pillow |
| MIT-0 | cffi |
| BSD | click, dill, fsspec, httpcore, httpcore2, httpx, httpx2, idna, jinja2, markupsafe, mpmath, multiprocess, networkx, pandas, protobuf, pycparser, pygments, python-dateutil, scenedetect, scipy, starlette, sympy, uvicorn, websockets, xxhash |
| Apache 2.0 | datasets, flatbuffers, hf-xet, huggingface-hub, ml-dtypes, onnx, opencv-python, opentelemetry-api, pyarrow, python-multipart, requests, safetensors, sentencepiece, tokenizers, transformers, tzdata |
| Apache 2.0 or BSD-3-Clause | cryptography |
| Apache 2.0 or BSD-2-Clause | packaging |
| ISC | shellingham |
| PSF 2.0 | typing-extensions |
| MPL 2.0 | certifi |
| MPL 2.0 and MIT | tqdm |
| Apache 2.0 and CNRI-Python | regex |
| several permissive licenses | numpy (BSD-3-Clause, 0BSD, MIT, Zlib, CC0-1.0), torch (Apache 2.0, BSD, MIT, ISC, Zlib, BSL-1.0) |

Some packages also carry libraries of their own under other licenses, listed in their license files: opencv-python, for example, includes FFmpeg.

### Node.js

The Claude bridge uses only Node's built-in modules and no npm packages.

### Programs from Homebrew

Setup installs these with Homebrew. Shot Library runs them as separate programs and doesn't distribute them.

| Program | License (from its Homebrew formula) |
|---|---|
| ffmpeg | GPL-3.0-or-later |
| yt-dlp | Unlicense |
| deno, installed with yt-dlp | MIT |
| curl-impersonate, installed with yt-dlp | MIT, with parts under Apache-2.0, BSD-3-Clause, curl, Zlib and other licenses |
| Python 3.13 | Python-2.0 (PSF) |
| uv | Apache-2.0 or MIT |
| Node.js | MIT |
| whisper-cpp, only for the optional speech step | MIT |

Homebrew also installs the libraries and programs these depend on, each under its own license; `brew info <name>` shows it.

## License texts

### SIL Open Font License 1.1 (Geist Mono)

```
Copyright 2024 The Geist Project Authors (https://github.com/vercel/geist-font.git)

This Font Software is licensed under the SIL Open Font License, Version 1.1.
This license is copied below, and is also available with a FAQ at:
https://openfontlicense.org


-----------------------------------------------------------
SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007
-----------------------------------------------------------

PREAMBLE
The goals of the Open Font License (OFL) are to stimulate worldwide
development of collaborative font projects, to support the font creation
efforts of academic and linguistic communities, and to provide a free and
open framework in which fonts may be shared and improved in partnership
with others.

The OFL allows the licensed fonts to be used, studied, modified and
redistributed freely as long as they are not sold by themselves. The
fonts, including any derivative works, can be bundled, embedded, 
redistributed and/or sold with any software provided that any reserved
names are not used by derivative works. The fonts and derivatives,
however, cannot be released under any other type of license. The
requirement for fonts to remain under this license does not apply
to any document created using the fonts or their derivatives.

DEFINITIONS
"Font Software" refers to the set of files released by the Copyright
Holder(s) under this license and clearly marked as such. This may
include source files, build scripts and documentation.

"Reserved Font Name" refers to any names specified as such after the
copyright statement(s).

"Original Version" refers to the collection of Font Software components as
distributed by the Copyright Holder(s).

"Modified Version" refers to any derivative made by adding to, deleting,
or substituting -- in part or in whole -- any of the components of the
Original Version, by changing formats or by porting the Font Software to a
new environment.

"Author" refers to any designer, engineer, programmer, technical
writer or other person who contributed to the Font Software.

PERMISSION & CONDITIONS
Permission is hereby granted, free of charge, to any person obtaining
a copy of the Font Software, to use, study, copy, merge, embed, modify,
redistribute, and sell modified and unmodified copies of the Font
Software, subject to the following conditions:

1) Neither the Font Software nor any of its individual components,
in Original or Modified Versions, may be sold by itself.

2) Original or Modified Versions of the Font Software may be bundled,
redistributed and/or sold with any software, provided that each copy
contains the above copyright notice and this license. These can be
included either as stand-alone text files, human-readable headers or
in the appropriate machine-readable metadata fields within text or
binary files as long as those fields can be easily viewed by the user.

3) No Modified Version of the Font Software may use the Reserved Font
Name(s) unless explicit written permission is granted by the corresponding
Copyright Holder. This restriction only applies to the primary font name as
presented to the users.

4) The name(s) of the Copyright Holder(s) or the Author(s) of the Font
Software shall not be used to promote, endorse or advertise any
Modified Version, except to acknowledge the contribution(s) of the
Copyright Holder(s) and the Author(s) or with their explicit written
permission.

5) The Font Software, modified or unmodified, in part or in whole,
must be distributed entirely under this license, and must not be
distributed under any other license. The requirement for fonts to
remain under this license does not apply to any document created
using the Font Software.

TERMINATION
This license becomes null and void if any of the above conditions are
not met.

DISCLAIMER
THE FONT SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT
OF COPYRIGHT, PATENT, TRADEMARK, OR OTHER RIGHT. IN NO EVENT SHALL THE
COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
INCLUDING ANY GENERAL, SPECIAL, INDIRECT, INCIDENTAL, OR CONSEQUENTIAL
DAMAGES, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF THE USE OR INABILITY TO USE THE FONT SOFTWARE OR FROM
OTHER DEALINGS IN THE FONT SOFTWARE.
```

### MIT License (TransNetV2 weights)

```
MIT License

Copyright (c) 2020 Tomáš Souček

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
