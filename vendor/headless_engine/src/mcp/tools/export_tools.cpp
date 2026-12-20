#include "mcp/tools/tools.h"
#include "mcp/tool_registry.h"
#include "mcp/serialization.h"
#include "core/errors.h"
#include "core/session.h"
#include "core/export.h"

namespace renderdoc::mcp::tools {

namespace {

std::string resolveOutputDir(const core::Session& session, const nlohmann::json& args) {
    if (args.contains("outputDir") && !args["outputDir"].is_null()) {
        std::string dir = args["outputDir"].get<std::string>();
        if (dir.empty())
            throw core::CoreError(core::CoreError::Code::InvalidPath, "outputDir must not be empty");
        return dir;
    }
    return session.exportDir();
}

std::string resolveOutputPath(const nlohmann::json& args) {
    if (args.contains("outputPath") && !args["outputPath"].is_null()) {
        std::string p = args["outputPath"].get<std::string>();
        if (p.empty())
            throw core::CoreError(core::CoreError::Code::InvalidPath, "outputPath must not be empty");
        return p;
    }
    return "";
}

void maybeSetEvent(core::Session& session, const nlohmann::json& args) {
    if (args.contains("eventId") && !args["eventId"].is_null()) {
        uint32_t eventId = args["eventId"].get<uint32_t>();
        session.setFrameEvent(eventId, false);
    }
}

} // namespace

void registerExportTools(ToolRegistry& registry) {

    // ── export_render_target ──────────────────────────────────────────────────
    registry.registerTool({
        "export_render_target",
        "Export an event's render target as a PNG file in-process without reopening the capture.",
        {{"type", "object"},
         {"properties", {
             {"eventId",    {{"type", "integer"},
                             {"description", "Optional event ID to seek to before exporting"}}},
             {"index",      {{"type", "integer"},
                             {"description", "Render target index (0-7), defaults to 0"},
                             {"default", 0}}},
             {"outputDir",  {{"type", "string"},
                             {"description", "Explicit output directory (optional)"}}},
             {"outputPath", {{"type", "string"},
                             {"description", "Explicit output PNG file path (optional)"}}}
         }}},
        [](mcp::ToolContext& ctx, const nlohmann::json& args) -> nlohmann::json {
            auto& session = ctx.session;
            maybeSetEvent(session, args);
            int index = args.value("index", 0);
            std::string dir = resolveOutputDir(session, args);
            std::string outPath = resolveOutputPath(args);
            auto result = core::exportRenderTarget(session, index, dir, outPath);
            return to_json(result);
        }
    });

    // ── export_texture ────────────────────────────────────────────────────────
    registry.registerTool({
        "export_texture",
        "Export a texture resource as an image (PNG/DDS/HDR/EXR/JPG/BMP/TGA) by resource ID.",
        {{"type", "object"},
         {"properties", {
             {"eventId",    {{"type", "integer"},
                             {"description", "Optional event ID to seek to before exporting"}}},
             {"resourceId", {{"type", "string"},
                             {"description", "Resource ID (e.g. ResourceId::123)"}}},
             {"mip",        {{"type", "integer"},
                             {"description", "Mip level, default 0"}}},
             {"layer",      {{"type", "integer"},
                             {"description", "Array layer, default 0"}}},
             {"format",     {{"type", "string"},
                             {"description", "Output image format (PNG/DDS/HDR/EXR/JPG/BMP/TGA), default PNG"},
                             {"default", "PNG"}}},
             {"outputDir",  {{"type", "string"},
                             {"description", "Explicit output directory (optional)"}}},
             {"outputPath", {{"type", "string"},
                             {"description", "Explicit output file path (optional)"}}}
         }},
         {"required", nlohmann::json::array({"resourceId"})}},
        [](mcp::ToolContext& ctx, const nlohmann::json& args) -> nlohmann::json {
            auto& session = ctx.session;
            maybeSetEvent(session, args);
            std::string idStr = args["resourceId"].get<std::string>();
            core::ResourceId id = parseResourceId(idStr);
            uint32_t mip   = args.value("mip",   0u);
            uint32_t layer = args.value("layer", 0u);
            std::string format = args.value("format", std::string("PNG"));
            std::string dir = resolveOutputDir(session, args);
            std::string outPath = resolveOutputPath(args);
            auto result = core::exportTexture(session, id, dir, mip, layer, format, outPath);
            return to_json(result);
        }
    });

    // ── export_buffer ─────────────────────────────────────────────────────────
    registry.registerTool({
        "export_buffer",
        "Export buffer data to a binary file.",
        {{"type", "object"},
         {"properties", {
             {"eventId",    {{"type", "integer"},
                             {"description", "Optional event ID to seek to before exporting"}}},
             {"resourceId", {{"type", "string"},
                             {"description", "Resource ID"}}},
             {"offset",     {{"type", "integer"},
                             {"description", "Byte offset, default 0"}}},
             {"size",       {{"type", "integer"},
                             {"description", "Byte count (0 = all), default 0"}}},
             {"outputDir",  {{"type", "string"},
                             {"description", "Explicit output directory (optional)"}}},
             {"outputPath", {{"type", "string"},
                             {"description", "Explicit output file path (optional)"}}}
         }},
         {"required", nlohmann::json::array({"resourceId"})}},
        [](mcp::ToolContext& ctx, const nlohmann::json& args) -> nlohmann::json {
            auto& session = ctx.session;
            maybeSetEvent(session, args);
            std::string idStr = args["resourceId"].get<std::string>();
            core::ResourceId id = parseResourceId(idStr);
            uint64_t offset = args.value("offset", uint64_t(0));
            uint64_t size   = args.value("size",   uint64_t(0));
            std::string dir = resolveOutputDir(session, args);
            std::string outPath = resolveOutputPath(args);
            auto result = core::exportBuffer(session, id, dir, offset, size, outPath);
            return to_json(result);
        }
    });

}

} // namespace renderdoc::mcp::tools
