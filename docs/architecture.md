<!-- SPDX-License-Identifier: Apache-2.0 -->
# How tan fits with the SDK

Back to the [README](../README.md).


```text
alp-sdk-vscode  ->  tan  ->  alp-sdk
VS Code UI          CLI      metadata, schemas, examples, west extensions
```

- `alp-sdk`: hardware metadata, schemas, examples, and the remaining
  `west alp-*` extensions.
- `tan`: SDK selection, planning, build execution, and the manifest that
  `flash`/`size`/`image` read.
- `alp-sdk-vscode`: an optional UI that invokes `tan`.

A successful build writes `build/system-manifest.yaml`, which records the
per-core artifacts and is reused by downstream commands.

