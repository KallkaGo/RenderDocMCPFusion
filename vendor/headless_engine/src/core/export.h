#pragma once
#include "core/types.h"
#include <string>
#include <optional>

namespace renderdoc::core {

class Session;

// Export the render target at the given index for the current event.
// rtIndex must be in [0, 7]. Writes to outputPath when non-empty, otherwise
// creates rt_<eid>_<idx>.png inside outputDir.
ExportResult exportRenderTarget(const Session& session,
                                int rtIndex,
                                const std::string& outputDir,
                                const std::string& outputPath = "");

// Export a texture resource (PNG/DDS/HDR/EXR/JPG/BMP/TGA). Omitted dimensions select all for DDS, zero otherwise.
ExportResult exportTexture(const Session& session,
                           ResourceId id,
                           const std::string& outputDir,
                           std::optional<uint32_t> mip = std::nullopt,
                           std::optional<uint32_t> layer = std::nullopt,
                           const std::string& format = "PNG",
                           const std::string& outputPath = "");

// Export buffer data to a binary file. size == 0 means read all remaining bytes.
ExportResult exportBuffer(const Session& session,
                          ResourceId id,
                          const std::string& outputDir,
                          uint64_t offset = 0,
                          uint64_t size = 0,
                          const std::string& outputPath = "");

} // namespace renderdoc::core
