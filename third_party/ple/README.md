# Vendored files from google-research/ple

Copied verbatim from [google-research/ple](https://github.com/google-research/ple)
at commit `5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2` (Apache-2.0, see `LICENSE`):

| File | Upstream path | SHA-256 |
|---|---|---|
| `protocol.py` | `kit/protocol.py` | `cbf8200aa1f3f807ad0dee02cb3ed67ea08363417c5832bade69bbc22313fa23` |
| `taskbridge.py` | `sample_submissions/minimal/taskbridge.py` | `2f15766091ff1be44d58128d690177c7756c75e06650a46f706533e6b31b12a6` |
| `LICENSE` | `LICENSE` | `c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4` |

All three files are still byte-identical upstream at
`40357c967e22240509792623c54ffd4a61e044d3` (checked 2026-12-22).

`taskbridge.py` is imported at runtime by `serve.py` and `harness/`.
`protocol.py` supplies the gate bridge's read/output limits and the offline
mock evaluator's frame parsing and request/usage validation.
Do not edit these files locally; update only by re-copying from upstream and
updating the vendored-file pins in
[`tests/test_manifest_and_frozen.py`](../../tests/test_manifest_and_frozen.py).
