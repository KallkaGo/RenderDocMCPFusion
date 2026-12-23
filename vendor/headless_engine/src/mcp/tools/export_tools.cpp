#include "mcp/tools/tools.h"
#include "mcp/tool_registry.h"
#include "mcp/serialization.h"
#include "core/errors.h"
#include "core/session.h"
#include "core/events.h"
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

uint64_t unsignedArgument(const nlohmann::json& args, const char* name, uint64_t maximum = UINT64_MAX) {
    if (!args.contains(name)) return 0;
    const auto& value = args.at(name);
    if (!value.is_number_integer() || (!value.is_number_unsigned() && value.get<int64_t>() < 0)
        || value.get<uint64_t>() > maximum)
        throw core::CoreError(core::CoreError::Code::ExportFailed, std::string("Invalid ") + name);
    return value.get<uint64_t>();
}

std::optional<uint32_t> dimension(const nlohmann::json& args, const char* name) {
    if (!args.contains(name)) return std::nullopt;
    return static_cast<uint32_t>(unsignedArgument(args, name, INT32_MAX));
}

void maybeSetEvent(core::Session& session, const nlohmann::json& args) {
    if (!args.contains("eventId")) return;
    const auto event = unsignedArgument(args, "eventId", UINT32_MAX);
    if (!event) throw core::CoreError(core::CoreError::Code::InvalidEventId, "Invalid eventId");
    const auto eid = static_cast<uint32_t>(event);
    core::getDrawInfo(session, eid); // Validate against the action tree without moving replay.
    session.setFrameEvent(eid, false);
}

} // namespace

void registerExportTools(ToolRegistry& registry) {

    // ── export_render_target ──────────────────────────────────────────────────
    registry.registerTool({
        "export_render_target",
        "Export an event's render target as a PNG file in-process without reopening the capture.",
        {{"type", "object"},
         {"properties", {
             {"eventId",    {{"type", "integer"}, {"minimum", 1}, {"maximum", UINT32_MAX},
                             {"description", "Optional event ID to seek to before exporting"}}},
             {"index",      {{"type", "integer"}, {"minimum", 0}, {"maximum", 7},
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
            int index = static_cast<int>(unsignedArgument(args, "index", 7));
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
             {"eventId",    {{"type", "integer"}, {"minimum", 1}, {"maximum", UINT32_MAX},
                             {"description", "Optional event ID to seek to before exporting"}}},
             {"resourceId", {{"type", "string"},
                             {"description", "Resource ID (e.g. ResourceId::123)"}}},
             {"mip",        {{"type", "integer"}, {"minimum", 0}, {"maximum", INT32_MAX},
                             {"description", "Mip level. Default all for DDS, 0 otherwise"}}},
             {"layer",      {{"type", "integer"}, {"minimum", 0}, {"maximum", INT32_MAX},
                             {"description", "Array slice. Default all for DDS, 0 otherwise"}}},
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
            auto mip = dimension(args, "mip");
            auto layer = dimension(args, "layer");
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
             {"eventId",    {{"type", "integer"}, {"minimum", 1}, {"maximum", UINT32_MAX},
                             {"description", "Optional event ID to seek to before exporting"}}},
             {"resourceId", {{"type", "string"},
                             {"description", "Resource ID"}}},
             {"offset",     {{"type", "integer"}, {"minimum", 0}, {"maximum", UINT64_MAX},
                             {"description", "Byte offset, default 0"}}},
             {"size",       {{"type", "integer"}, {"minimum", 0}, {"maximum", UINT64_MAX},
                             {"description", "Byte count (0 = remaining), default 0"}}},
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
            uint64_t offset = unsignedArgument(args, "offset");
            uint64_t size   = unsignedArgument(args, "size");
            std::string dir = resolveOutputDir(session, args);
            std::string outPath = resolveOutputPath(args);
            auto result = core::exportBuffer(session, id, dir, offset, size, outPath);
            return to_json(result);
        }
    });

}

} // namespace renderdoc::mcp::tools
