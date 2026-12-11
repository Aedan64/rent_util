import Foundation
import ImageIO
import PDFKit
import Vision

enum ScanError: LocalizedError {
    case unreadable, pageLimit
    var errorDescription: String? {
        switch self {
        case .unreadable: return "This file could not be read."
        case .pageLimit: return "OCR supports PDFs of up to 20 pages."
        }
    }
}

func recognize(_ handler: VNImageRequestHandler) throws -> String {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["en-US"]
    try handler.perform([request])
    // Vision can return the label and price as separate observations on the same row.
    var rows: [[VNRecognizedTextObservation]] = []
    let observations = (request.results ?? []).sorted { $0.boundingBox.midY > $1.boundingBox.midY }
    for observation in observations {
        let box = observation.boundingBox
        if let anchor = rows.last?.first?.boundingBox,
           abs(box.midY - anchor.midY) <= min(box.height, anchor.height) / 2 {
            rows[rows.count - 1].append(observation)
        } else {
            rows.append([observation])
        }
    }
    return rows.map { row in
        row.sorted { $0.boundingBox.minX < $1.boundingBox.minX }
            .compactMap { $0.topCandidates(1).first?.string }
            .joined(separator: " ")
    }.joined(separator: "\n")
}

func readPDF(_ url: URL) throws -> String {
    guard let document = PDFDocument(url: url), !document.isLocked, document.pageCount > 0 else {
        throw ScanError.unreadable
    }
    guard document.pageCount <= 20 else { throw ScanError.pageLimit }
    return try (0..<document.pageCount).map { index in
        guard let page = document.page(at: index) else { throw ScanError.unreadable }
        if let text = page.string, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return text
        }
        let bounds = page.bounds(for: .mediaBox)
        let scale = 2400 / max(bounds.width, bounds.height)
        guard scale.isFinite, scale > 0,
              let context = CGContext(data: nil, width: Int(ceil(bounds.width * scale)),
                                      height: Int(ceil(bounds.height * scale)), bitsPerComponent: 8,
                                      bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                      bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
            throw ScanError.unreadable
        }
        context.setFillColor(CGColor(gray: 1, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: context.width, height: context.height))
        context.scaleBy(x: scale, y: scale)
        page.draw(with: .mediaBox, to: context)
        guard let image = context.makeImage() else { throw ScanError.unreadable }
        return try recognize(VNImageRequestHandler(cgImage: image, options: [:]))
    }.joined(separator: "\n\u{000C}\n")
}

do {
    let url = URL(fileURLWithPath: CommandLine.arguments[1])
    let text: String
    if url.pathExtension.lowercased() == "pdf" {
        text = try readPDF(url)
    } else {
        guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
              let image = CGImageSourceCreateThumbnailAtIndex(source, 0, [
                  kCGImageSourceCreateThumbnailFromImageAlways: true,
                  kCGImageSourceCreateThumbnailWithTransform: true,
                  kCGImageSourceThumbnailMaxPixelSize: 3600
              ] as CFDictionary) else { throw ScanError.unreadable }
        text = try recognize(VNImageRequestHandler(cgImage: image, options: [:]))
    }
    print(text)
} catch {
    FileHandle.standardError.write(Data(error.localizedDescription.utf8))
    exit(1)
}
