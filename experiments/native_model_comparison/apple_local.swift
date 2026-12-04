// One on-device tool decision over an owned synthetic native_intent.prepare body.
// Build on macOS 27 with xcrun swiftc -parse-as-library apple_local.swift -o <output>.
import Darwin
import Foundation
import FoundationModels

private typealias Object = [String: Any]
private let identity = "Apple FoundationModels.SystemLanguageModel.default"
private enum InputError: Error { case packet, schema, size }

// Capture the model's arguments before an engineering tool or follow-up can run.
private struct Decision: Error {
    let name: String
    let argumentJSON: String
}

private struct DecisionTool: Tool {
    let name: String
    let description: String
    let parameters: GenerationSchema

    func call(arguments: GeneratedContent) async throws -> String {
        throw Decision(name: name, argumentJSON: arguments.jsonString)
    }
}

private func parameterSchema(_ toolName: String, _ object: Object) throws -> GenerationSchema {
    guard Set(object.keys) == ["type", "properties", "required", "additionalProperties"],
          object["type"] as? String == "object", object["additionalProperties"] as? Bool == false,
          let fields = object["properties"] as? [String: Object],
          let names = object["required"] as? [String], Set(names) == Set(fields.keys),
          names.count == fields.count, names.count <= 16 else { throw InputError.schema }
    let properties = try names.map { name -> DynamicGenerationSchema.Property in
        guard let field = fields[name], !name.isEmpty, name.utf8.count <= 80 else { throw InputError.schema }
        let fieldSchema: DynamicGenerationSchema
        if Set(field.keys) == ["type", "enum"], field["type"] as? String == "string",
           let choices = field["enum"] as? [String], !choices.isEmpty, Set(choices).count == choices.count {
            fieldSchema = .init(name: toolName + "_" + name, anyOf: choices)
        } else if Set(field.keys) == ["type"], field["type"] as? String == "string" {
            fieldSchema = .init(type: String.self)
        } else if Set(field.keys) == ["type"], field["type"] as? [String] == ["string", "null"] {
            fieldSchema = .init(name: toolName + "_" + name, anyOf: [.init(type: String.self), .null])
        } else {
            throw InputError.schema
        }
        return .init(name: name, schema: fieldSchema)
    }
    return try GenerationSchema(root: .init(name: toolName, properties: properties), dependencies: [])
}

private struct Packet {
    let instructions: String
    let prompt: String
    let tools: [DecisionTool]
    let tokenLimit: Int
    let toolMode: GenerationOptions.ToolCallingMode

    init() throws {
        let limit = 64 * 1024
        let data = FileHandle.standardInput.readData(ofLength: limit + 1)
        guard !data.isEmpty, data.count <= limit else { throw InputError.size }
        guard let body = try JSONSerialization.jsonObject(with: data) as? Object,
              let instructions = body["instructions"] as? String, !instructions.isEmpty,
              let messages = body["input"] as? [Object], messages.count == 1,
              messages[0]["role"] as? String == "user", let prompt = messages[0]["content"] as? String,
              !prompt.isEmpty, let definitions = body["tools"] as? [Object], (1...12).contains(definitions.count),
              let policy = body["tool_choice"] as? String, ["auto", "required"].contains(policy),
              body["parallel_tool_calls"] as? Bool == false,
              let tokenLimit = body["max_output_tokens"] as? Int, (1...2048).contains(tokenLimit)
        else { throw InputError.packet }
        self.instructions = instructions
        self.prompt = prompt
        self.tokenLimit = tokenLimit
        self.toolMode = policy == "required" ? .required : .allowed
        self.tools = try definitions.map { tool in
            guard Set(tool.keys) == ["type", "name", "description", "strict", "parameters"],
                  tool["type"] as? String == "function", tool["strict"] as? Bool == true,
                  let name = tool["name"] as? String, !name.isEmpty, name.utf8.count <= 80,
                  let description = tool["description"] as? String,
                  let schema = tool["parameters"] as? Object else { throw InputError.schema }
            return try DecisionTool(name: name, description: description, parameters: parameterSchema(name, schema))
        }
        guard Set(tools.map(\.name)).count == tools.count else { throw InputError.schema }
    }
}

private func status(of model: SystemLanguageModel) -> String {
    switch model.availability {
    case .available: return "available"
    case .unavailable(.deviceNotEligible): return "device_not_eligible"
    case .unavailable(.appleIntelligenceNotEnabled): return "apple_intelligence_disabled"
    case .unavailable(.modelNotReady): return "model_not_ready"
    case .unavailable: return "unavailable"
    @unknown default: return "unknown_availability"
    }
}

private func generationFailure(_ error: Error) -> String {
    guard let modelError = error as? LanguageModelError else {
        return "generation_failed:" + String(reflecting: type(of: error))
    }
    switch modelError {
    case .contextSizeExceeded: return "context_size_exceeded"
    case .guardrailViolation: return "guardrail_violation"
    case .refusal: return "model_refusal"
    case .rateLimited: return "rate_limited"
    case .timeout: return "model_timeout"
    case .unsupportedLanguageOrLocale: return "unsupported_language"
    case .unsupportedCapability: return "unsupported_capability"
    case .unsupportedGenerationGuide: return "unsupported_generation_guide"
    case .unsupportedTranscriptContent: return "unsupported_transcript"
    @unknown default: return "other_model_error"
    }
}

private func rssBytes() -> Any {
    var usage = rusage()
    return getrusage(RUSAGE_SELF, &usage) == 0 ? usage.ru_maxrss as Any : NSNull()
}

private func decide(_ packet: Packet, model: SystemLanguageModel) async -> Object {
    let start = DispatchTime.now().uptimeNanoseconds
    let session = LanguageModelSession(model: model, tools: packet.tools, instructions: packet.instructions)
    var result: Object
    do {
        let options = GenerationOptions(samplingMode: .greedy, maximumResponseTokens: packet.tokenLimit,
                                        toolCallingMode: packet.toolMode)
        let answer = try await session.respond(to: packet.prompt, options: options)
        result = ["status": "error", "reason": "no_tool_decision", "original_reply": answer.content]
    } catch {
        let underlying = (error as? LanguageModelSession.ToolCallError)?.underlyingError ?? error
        if let choice = underlying as? Decision,
           let arguments = try? JSONSerialization.jsonObject(with: Data(choice.argumentJSON.utf8)) as? Object {
            result = ["status": "ok", "name": choice.name, "arguments": arguments]
        } else {
            result = ["status": "error", "reason": generationFailure(underlying)]
        }
    }
    let calls = session.transcript.flatMap { entry -> [Transcript.ToolCall] in
        if case .toolCalls(let calls) = entry { return Array(calls) }
        return []
    }
    if calls.count > 1 {
        result = ["status": "error", "reason": "multiple_tool_decisions",
                  "original_calls": calls.map { ["name": $0.toolName, "arguments_json": $0.arguments.jsonString] }]
    }
    let usage = session.usage
    result["input_tokens"] = usage.input.totalTokenCount > 0 ? usage.input.totalTokenCount as Any : NSNull()
    result["output_tokens"] = usage.output.totalTokenCount > 0 ? usage.output.totalTokenCount as Any : NSNull()
    result["provider_ms"] = Double(DispatchTime.now().uptimeNanoseconds - start) / 1_000_000
    return result
}

@main
private struct AppleLocal {
    static func main() async {
        var result: Object
        do {
            switch Array(CommandLine.arguments.dropFirst()) {
            case ["--probe"]:
                let model = SystemLanguageModel.default
                result = ["status": "ok", "availability": status(of: model)]
                if model.isAvailable {
                    result["context_tokens"] = model.contextSize
                    result["native_tool_calling"] = model.capabilities.contains(.toolCalling)
                    result["guided_generation"] = model.capabilities.contains(.guidedGeneration)
                }
            case ["--check-request"]:
                let packet = try Packet()
                result = ["status": "ok", "tools": packet.tools.map(\.name),
                          "schemas": try packet.tools.map {
                            try JSONSerialization.jsonObject(with: JSONEncoder().encode($0.parameters))
                          }]
            case ["--decide"]:
                let packet = try Packet()
                let model = SystemLanguageModel.default
                if !model.isAvailable {
                    result = ["status": "error", "reason": status(of: model)]
                } else if !model.capabilities.contains(.toolCalling) {
                    result = ["status": "error", "reason": "native_tool_calling_unavailable"]
                } else {
                    result = await decide(packet, model: model)
                }
            default:
                result = ["status": "error", "reason": "expected_probe_check_request_or_decide"]
            }
        } catch {
            result = ["status": "error", "reason": "invalid_input_or_schema"]
        }
        result["model"] = identity
        result["client_peak_rss_bytes"] = rssBytes()
        guard let data = try? JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]) else {
            print("{\"status\":\"error\",\"reason\":\"output_encoding_failed\"}")
            exit(1)
        }
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([10]))
        if result["status"] as? String != "ok" { exit(1) }
    }
}
