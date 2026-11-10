// stdin/stdout only: no filesystem staging, tools, or remote model provider.
import Foundation
import FoundationModels
import ImageIO

// Exit status: 2 unavailable, 3 bad input, 4 model error/refusal, 5 guardrail.
@available(macOS 27.0, *)
func transcribe(_ image: CGImage) async -> Int32 {
    let model = SystemLanguageModel.default
    guard model.availability == .available else { return 2 }
    do {
        let session = LanguageModelSession(model: model, instructions:
            "You transcribe handwriting exactly. Output only the text, line by line, no commentary.")
        let response = try await session.respond {
            "Transcribe the handwritten text in this image, one line per written line."
            Attachment(image)
        }
        guard !response.content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return 4 }
        FileHandle.standardOutput.write(Data(response.content.utf8))
        return 0
    } catch LanguageModelError.guardrailViolation(_) {
        return 5
    } catch LanguageModelSession.GenerationError.guardrailViolation(_) {
        return 5
    } catch {
        return 4
    }
}

if CommandLine.arguments == [CommandLine.arguments[0], "--version"] {
    print("onyx-handwriting 1")
    exit(0)
}
guard CommandLine.arguments.count == 1 else { exit(3) }
if #available(macOS 27.0, *) {
    let limit = 8 * 1024 * 1024
    var data = Data()
    do {
        while let chunk = try FileHandle.standardInput.read(upToCount: min(65536, limit + 1 - data.count)), !chunk.isEmpty {
            data.append(chunk)
            if data.count > limit { exit(3) }
        }
    } catch { exit(3) }
    guard data.starts(with: [137, 80, 78, 71, 13, 10, 26, 10]),
          let source = CGImageSourceCreateWithData(data as CFData, nil),
          CGImageSourceGetCount(source) == 1,
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else { exit(3) }
    exit(await transcribe(image))
} else {
    exit(2)
}
