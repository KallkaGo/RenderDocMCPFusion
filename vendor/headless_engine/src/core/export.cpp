#include "core/export.h"
#include "core/errors.h"
#include "core/session.h"

#include <renderdoc_replay.h>

#include <algorithm>
#include <cctype>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <sstream>

namespace fs = std::filesystem;

namespace renderdoc::core {

namespace {

fs::path toFsPath(const std::string& utf8) {
    return fs::u8path(utf8);
}

std::string fsPathToUtf8(const fs::path& p) {
    return p.u8string();
}

FileType parseFileType(const std::string& format, std::string& extOut) {
    std::string upper = format;
    std::transform(upper.begin(), upper.end(), upper.begin(),
                   [](unsigned char c) { return static_cast<char>(std::toupper(c)); });
    if (upper.empty() || upper == "PNG") { extOut = ".png"; return FileType::PNG; }
    if (upper == "DDS")                  { extOut = ".dds"; return FileType::DDS; }
    if (upper == "HDR")                  { extOut = ".hdr"; return FileType::HDR; }
    if (upper == "EXR")                  { extOut = ".exr"; return FileType::EXR; }
    if (upper == "JPG" || upper == "JPEG") { extOut = ".jpg"; return FileType::JPG; }
    if (upper == "BMP")                  { extOut = ".bmp"; return FileType::BMP; }
    if (upper == "TGA")                  { extOut = ".tga"; return FileType::TGA; }
    throw CoreError(CoreError::Code::ExportFailed,
                    "Unsupported texture export format: " + format);
}

// Convert our uint64_t ResourceId alias back to the RenderDoc ::ResourceId struct.
::ResourceId toRdcResourceId(core::ResourceId id) {
    ::ResourceId rdcId;
    static_assert(sizeof(::ResourceId) == sizeof(uint64_t), "ResourceId size mismatch");
    std::memcpy(&rdcId, &id, sizeof(rdcId));
    return rdcId;
}

// Convert RenderDoc ::ResourceId struct to our uint64_t alias.
core::ResourceId fromRdcResourceId(::ResourceId id) {
    uint64_t raw = 0;
    std::memcpy(&raw, &id, sizeof(raw));
    return raw;
}

// Sanitize a string for use in a filename (replace :: with __ and : with _).
std::string sanitizeForFilename(const std::string& s) {
    std::string out = s;
    for (size_t i = 0; i < out.size(); i++) {
        if (out[i] == ':' && i + 1 < out.size() && out[i + 1] == ':') {
            out[i]     = '_';
            out[i + 1] = '_';
        } else if (out[i] == ':') {
            out[i] = '_';
        }
    }
    return out;
}

} // namespace

// ── exportRenderTarget ────────────────────────────────────────────────────────

ExportResult exportRenderTarget(const Session& session,
                                int rtIndex,
                                const std::string& outputDir,
                                const std::string& outputPathOverride)
{
    auto* ctrl = session.controller();
    if (!ctrl)
        throw CoreError(CoreError::Code::NoCaptureOpen,
                        "No capture is open. Call open_capture first.");

    // Walk the action tree to find the current event and retrieve its output RT.
    const uint32_t eventId = session.currentEventId();
    const auto& actions = ctrl->GetRootActions();

    ::ResourceId rtResourceId;
    bool found = false;

    std::function<bool(const rdcarray<ActionDescription>&)> findAction;
    findAction = [&](const rdcarray<ActionDescription>& acts) -> bool {
        for (const auto& action : acts) {
            if (action.eventId == eventId) {
                if (rtIndex >= 0 && rtIndex < 8)
                    rtResourceId = action.outputs[rtIndex];
                found = true;
                return true;
            }
            if (!action.children.empty() && findAction(action.children))
                return true;
        }
        return false;
    };
    findAction(actions);

    if (!found)
        throw CoreError(CoreError::Code::InvalidEventId,
                        "Current event not found in action list. Call goto_event first.");

    if (rtResourceId == ::ResourceId::Null())
        throw CoreError(CoreError::Code::ExportFailed,
                        "No render target bound at index " + std::to_string(rtIndex) +
                        " for event " + std::to_string(eventId));

    // Build output path.
    fs::path outFsPath;
    if (!outputPathOverride.empty()) {
        outFsPath = toFsPath(outputPathOverride);
        if (outFsPath.has_parent_path())
            fs::create_directories(outFsPath.parent_path());
    } else {
        fs::path dirFs = toFsPath(outputDir);
        fs::create_directories(dirFs);
        std::ostringstream filename;
        filename << "rt_" << eventId << "_" << rtIndex << ".png";
        outFsPath = dirFs / filename.str();
    }
    std::string outputPath = fsPathToUtf8(outFsPath);

    // Save as PNG.
    TextureSave saveData = {};
    saveData.resourceId = rtResourceId;
    saveData.destType   = FileType::PNG;
    saveData.alpha      = AlphaMapping::Preserve;

    ResultDetails res = ctrl->SaveTexture(saveData, rdcstr(outputPath.c_str()));
    if (!res.OK())
        throw CoreError(CoreError::Code::ExportFailed,
                        "Failed to save render target: " + std::string(res.Message().c_str()));

    // Retrieve texture dimensions via O(1) cache.
    const core::ResourceId rawId = fromRdcResourceId(rtResourceId);
    uint32_t width = 0, height = 0;
    const auto& texMap = session.texturesById();
    auto it = texMap.find(rawId);
    if (it != texMap.end()) {
        width  = it->second.width;
        height = it->second.height;
    }

    std::error_code ec;
    uint64_t byteSize = static_cast<uint64_t>(fs::file_size(outFsPath, ec));
    if (ec) byteSize = 0;

    ExportResult result;
    result.outputPath  = outputPath;
    result.byteSize    = byteSize;
    result.eventId     = eventId;
    result.rtIndex     = rtIndex;
    result.width       = width;
    result.height      = height;
    result.resourceId  = rawId;
    return result;
}

// ── exportTexture ─────────────────────────────────────────────────────────────

ExportResult exportTexture(const Session& session,
                           ResourceId id,
                           const std::string& outputDir,
                           uint32_t mip,
                           uint32_t layer,
                           const std::string& format,
                           const std::string& outputPathOverride)
{
    auto* ctrl = session.controller();
    if (!ctrl)
        throw CoreError(CoreError::Code::NoCaptureOpen,
                        "No capture is open. Call open_capture first.");

    std::string ext;
    FileType fileType = parseFileType(format, ext);
    ::ResourceId rdcId = toRdcResourceId(id);

    fs::path outFsPath;
    if (!outputPathOverride.empty()) {
        outFsPath = toFsPath(outputPathOverride);
        if (outFsPath.has_parent_path())
            fs::create_directories(outFsPath.parent_path());
    } else {
        std::string idStr = "ResourceId__" + std::to_string(id);
        fs::path dirFs = toFsPath(outputDir);
        fs::create_directories(dirFs);
        std::string filename = "tex_" + idStr + "_mip" + std::to_string(mip) + ext;
        outFsPath = dirFs / filename;
    }
    std::string outputPath = fsPathToUtf8(outFsPath);

    TextureSave saveData = {};
    saveData.resourceId          = rdcId;
    saveData.mip                 = static_cast<int32_t>(mip);
    saveData.slice.sliceIndex    = static_cast<int32_t>(layer);
    saveData.destType            = fileType;
    saveData.alpha               = AlphaMapping::Preserve;

    ResultDetails res = ctrl->SaveTexture(saveData, rdcstr(outputPath.c_str()));
    if (!res.OK())
        throw CoreError(CoreError::Code::ExportFailed,
                        "Failed to save texture: " + std::string(res.Message().c_str()));

    uint32_t width = 0, height = 0;
    const auto& texMap = session.texturesById();
    auto it = texMap.find(id);
    if (it != texMap.end()) {
        width  = it->second.width;
        height = it->second.height;
    }

    std::error_code ec;
    uint64_t byteSize = static_cast<uint64_t>(fs::file_size(outFsPath, ec));
    if (ec) byteSize = 0;

    ExportResult result;
    result.outputPath = outputPath;
    result.byteSize   = byteSize;
    result.width      = width;
    result.height     = height;
    result.resourceId = id;
    result.mip        = mip;
    result.layer      = layer;
    return result;
}

// ── exportBuffer ──────────────────────────────────────────────────────────────

ExportResult exportBuffer(const Session& session,
                          ResourceId id,
                          const std::string& outputDir,
                          uint64_t offset,
                          uint64_t size,
                          const std::string& outputPathOverride)
{
    auto* ctrl = session.controller();
    if (!ctrl)
        throw CoreError(CoreError::Code::NoCaptureOpen,
                        "No capture is open. Call open_capture first.");

    ::ResourceId rdcId = toRdcResourceId(id);
    rdcarray<byte> data = ctrl->GetBufferData(rdcId, offset, size);

    fs::path outFsPath;
    if (!outputPathOverride.empty()) {
        outFsPath = toFsPath(outputPathOverride);
        if (outFsPath.has_parent_path())
            fs::create_directories(outFsPath.parent_path());
    } else {
        std::string idStr = "ResourceId__" + std::to_string(id);
        fs::path dirFs = toFsPath(outputDir);
        fs::create_directories(dirFs);
        outFsPath = dirFs / ("buf_" + idStr + ".bin");
    }
    std::string outputPath = fsPathToUtf8(outFsPath);

    std::ofstream ofs(outFsPath, std::ios::binary);
    if (!ofs)
        throw CoreError(CoreError::Code::ExportFailed,
                        "Failed to open output file: " + outputPath);
    ofs.write(reinterpret_cast<const char*>(data.data()),
              static_cast<std::streamsize>(data.size()));
    ofs.close();

    ExportResult result;
    result.outputPath    = outputPath;
    result.byteSize      = static_cast<uint64_t>(data.size());
    result.resourceId    = id;
    result.offset        = offset;
    result.requestedSize = size;
    return result;
}

} // namespace renderdoc::core
