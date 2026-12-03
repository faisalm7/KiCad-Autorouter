# Apple on-device decision probe

The experiment calls `FoundationModels.SystemLanguageModel.default` on the Mac. It uses Apple's installed model, requires no key and exposes no network client, cloud model, file-editing tool or shell to the model. Apple documents offline operation and no inference fee. Hardware time, energy and contention with KiCad still matter. The developer agreement and the framework's acceptable-use requirements apply. Copperpath distributes no Apple model weights. [Framework](https://developer.apple.com/foundation-models-framework/) · [On-device inference](https://www.apple.com/newsroom/2025/09/apples-foundation-models-framework-unlocks-new-intelligent-app-experiences/) · [Terms](https://developer.apple.com/support/terms/acceptable-use-requirements-for-the-foundation-models-framework/)

The December 3 probe on the 16 GiB arm64 Mac returned **available**, **8,192 context tokens**, native tool calling and guided generation. This experiment uses the macOS 27 SDK's required tool-call mode. Availability depends on hardware, OS/language support, Apple Intelligence settings and assets already present. Apple lists up to 8 or 14 GB of asset storage for supported Macs depending on hardware. Two on-device AFM 3 variants exist. This probe reports the public API identity and OS build. The exact weight revision is unknown. Windows would require another provider. [System requirements](https://support.apple.com/en-us/121115) · [Model family](https://machinelearning.apple.com/research/introducing-third-generation-of-apple-foundation-models) · [SDK changes](https://developer.apple.com/documentation/updates/foundationmodels)

Compile once with the existing Xcode toolchain. The binary belongs in the private study run directory.

```
xcrun swiftc -swift-version 6 -parse-as-library -target arm64-apple-macos27.0 \
  experiments/native_model_comparison/apple_local.swift -o "$RUN_DIR/apple_local"
"$RUN_DIR/apple_local" --probe
```

`--check-request` takes the exact bytes of Copperpath's `native_intent.prepare(...)["body"]` on standard input. It checks the strict offered function contracts and emits their effective native schemas without inference. Unknown field types and unsupported constraints fail closed. The adapter preserves required nullable values, enums, permitted fields, offered-tool order, task text, instructions and output cap.

For an authorized frozen case, `--decide` takes the same input and requests one decision in a fresh local session. It selects greedy decoding and requires a native function call. The callback returns the tool name and original arguments to the caller by interrupting the generation before any tool output or engineering action. The parent records that original choice, then separately applies ordinary Copperpath checks. A text answer or more than one observed call fails. Error output is JSON even when the exit code is nonzero. The parent enforces the wall deadline and process/resource limits. A zero token count reported by an interrupted Apple session is represented as unknown.

`provider_ms` includes session creation and selection. The experiment runner also times process startup, validation and the complete task. `client_peak_rss_bytes` is this particular helper process's high-water resident memory. The sampling runner should report baseline and maximum concurrent resident memory of Apple's on-device inference service processes separately. Multiple instances and other apps can share their pages. These observations establish neither exclusive model RAM nor the size of GPU allocations. Do not force a cache eviction to obtain a cold-start figure.
