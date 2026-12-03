# Reproduce the native editor decision comparison

The original population and scoring rules are in commit `cdc501346`. This directory is an evaluation tool. Copperpath's installed editor and production hosted client are unchanged.

## Verify the comparison without credentials

From the repository root, run the following with the project's Python 3.11.

```sh
python -B -m experiments.native_model_comparison.hosted_packets
python -B -m unittest experiments.native_model_comparison.test_comparison experiments.native_model_comparison.test_anthropic_worker tests.test_native_editor_intent
```

The first command regenerates ten original request bodies from the recorded synthetic disclosures in `wire-fixtures.json`, verifies each hash and translates the exact tools and facts to Anthropic Messages. It prints the joint prospective reservation and makes zero network calls. The second command exercises tool arguments, clarification behavior, stale-context protections and malformed replies. Neither command requires an API key, a board archive or a paid account. The recorded second-turn observations reproduce the inputs. Task credit requires the actual preceding tool result.

The standalone Haiku worker accepts only the published synthetic packet hashes. A credential-free TLS handshake in the actual worker can be verified with `python -B -m experiments.native_model_comparison.anthropic_worker --probe` from the project Python 3.11. It sends zero HTTP requests. The comparison controller and its private, one-time spending authorization stay on the owner’s Mac.

## Repeat a native profile on the prepared Mac

The full engineering path needs the pinned KiCad 10.0.8 installation, owned project copies, the verified editor-generated indicator captures and the Apple model already available. The track fixture pins the owned project bytes. The resistor fixture records a real unsaved value change made through the editor. A fresh study needs a fresh exact editor PID, document identity, current capture and passing resource check. Preserve previous results and supply a new output directory. See `apple-local.md` for compiling the adapter with the macOS 27 SDK.

```sh
python -B -m experiments.native_model_comparison.study --help
```

Pass `controlled` to check the application using the predeclared expected tool decisions. Pass `apple` to make local inference calls with an identified open editor. Both take `--scope`, `--editor`, `--resistor`, `--app`, `--adapter` and `--output`. The first three point to the local preparation receipt, current owned editor session receipt and unsaved resistor capture receipt. The controller preserves each observed raw decision and stops on resource or transport uncertainty. On the original host the private preparation is recorded in `.runs/native-model-comparison-001/continuation.json`. The original editor sessions closed after preserving the unsaved capture and verifying both originals.

Run the entire comparison and every engineering check in the project’s Python 3.11. KiCad’s bundled wx Python 3.9 can display the masked form. It rejected the native check’s strict terminal zip in the first hosted attempt. The recorded Sol decision and cost were verified independently. Its interrupted first task and unattempted dependent revision stay in the original population. The remaining segment preserves those rows before grading the independent tasks. A subsequent offline check can verify the response without making another paid call.

For a completed profile report, run `python -m experiments.native_model_comparison.summary path/to/results.json`. You can pass several reports. The output keeps raw choices, application outcomes, unserved turns and checked previews separate. Each preview time includes the preceding measured turns for that task. Setup, gaps between runs and operator time require separate observations. API cost per completed task includes failed attempts and stays unknown when any bill is unresolved or no task succeeded. Use the private ledger to account for any interrupted segment before producing a final hosted profile.

The compact public evidence includes raw synthetic decisions, measured costs, memory, timing, guarded outcomes and engineering control results. Local native reports and captures remain on the owner’s Mac. [Model decision](../../docs/native-copilot-model-decision.md) · [Per-turn evidence](../../evidence/native-model-screen-001.json) · [Provider sources](provider-sources.md)
