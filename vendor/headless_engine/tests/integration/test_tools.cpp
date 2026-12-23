#include <gtest/gtest.h>
#include "mcp/tool_registry.h"
#include "mcp/tools/tools.h"
#include "core/session.h"
#include "core/diff_session.h"
#include <filesystem>
#include <fstream>
#include <random>
#include "core/errors.h"

#ifdef _WIN32
#include <windows.h>
#endif

using json = nlohmann::json;
namespace fs = std::filesystem;
using renderdoc::core::Session;
using renderdoc::core::DiffSession;
using renderdoc::mcp::ToolContext;
using renderdoc::mcp::ToolRegistry;
namespace tools = renderdoc::mcp::tools;

// Helper: try opening the capture in an SEH-guarded block so that headless
// machines without a GPU driver don't crash the entire test suite.
// The actual call is in openCaptureImpl which may throw SEH exceptions.
// doOpenCaptureSEH wraps it with __try/__except (no C++ objects allowed).
#ifdef _WIN32
static void openCaptureImpl(Session* s);

#pragma warning(push)
#pragma warning(disable: 4611)  // setjmp interaction
static bool doOpenCaptureSEH(Session* s)
{
    __try
    {
        openCaptureImpl(s);
        return true;
    }
    __except(EXCEPTION_EXECUTE_HANDLER)
    {
        return false;
    }
}
#pragma warning(pop)

static void openCaptureImpl(Session* s)
{
    try {
        s->open(TEST_RDC_PATH);
    } catch (const std::exception& e) {
        std::cerr << "Capture open failed: " << e.what() << std::endl;
        throw;
    }
}
#endif

class RenderdocToolTest : public ::testing::Test {
protected:
    static void SetUpTestSuite() {
        tools::registerSessionTools(s_registry);
        tools::registerEventTools(s_registry);
        tools::registerPipelineTools(s_registry);
        tools::registerExportTools(s_registry);
        tools::registerInfoTools(s_registry);
        tools::registerResourceTools(s_registry);
        tools::registerShaderTools(s_registry);

        // Open test capture
#ifdef _WIN32
        if(!doOpenCaptureSEH(&s_session))
        {
            s_skipAll = true;
            return;
        }
#else
        s_registry.callTool("open_capture", ToolContext{s_session, s_diffSession},
            {{"path", TEST_RDC_PATH}});
#endif
        ASSERT_TRUE(s_session.isOpen()) << "open_capture failed";

        // Navigate to first draw call
        auto draws = s_registry.callTool("list_draws", ToolContext{s_session, s_diffSession}, json::object());
        ASSERT_TRUE(draws.contains("draws"));
        ASSERT_GT(draws["draws"].size(), 0u);
        uint32_t firstDrawEid = draws["draws"][0]["eventId"].get<uint32_t>();
        s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", firstDrawEid}});
        s_firstDrawEventId = firstDrawEid;
    }

    static void TearDownTestSuite() {
        s_session.close();
    }

    void SetUp() override {
        if(s_skipAll)
            GTEST_SKIP() << "RenderDoc replay not available (no GPU or driver on this machine)";
    }

    static Session s_session;
    static DiffSession s_diffSession;
    static ToolRegistry s_registry;
    static uint32_t s_firstDrawEventId;
    static bool s_skipAll;
};

Session RenderdocToolTest::s_session;
DiffSession RenderdocToolTest::s_diffSession;
ToolRegistry RenderdocToolTest::s_registry;
uint32_t RenderdocToolTest::s_firstDrawEventId = 0;
bool RenderdocToolTest::s_skipAll = false;

// -- open_capture -------------------------------------------------------------

TEST_F(RenderdocToolTest, OpenCapture_OpensCapture)
{
    EXPECT_TRUE(s_session.isOpen());
}

TEST_F(RenderdocToolTest, OpenCapture_InvalidPath_Throws)
{
    EXPECT_THROW(
        s_registry.callTool("open_capture", ToolContext{s_session, s_diffSession}, {{"path", "/nonexistent.rdc"}}),
        std::exception);

    // Re-open the valid capture so other tests still work
    auto result = s_registry.callTool("open_capture", ToolContext{s_session, s_diffSession},
        {{"path", TEST_RDC_PATH}});
    ASSERT_FALSE(result.empty());
    // Re-navigate to the first draw
    auto draws = s_registry.callTool("list_draws", ToolContext{s_session, s_diffSession}, json::object());
    if(draws.contains("draws") && draws["draws"].size() > 0)
    {
        uint32_t eid = draws["draws"][0]["eventId"].get<uint32_t>();
        s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", eid}});
    }
}

// -- list_events --------------------------------------------------------------

TEST_F(RenderdocToolTest, ListEvents_ReturnsNonEmpty)
{
    auto result = s_registry.callTool("list_events", ToolContext{s_session, s_diffSession}, json::object());
    ASSERT_TRUE(result.is_array());
    EXPECT_GT(result.size(), 0u);
}

TEST_F(RenderdocToolTest, ListEvents_InvalidFilter_ReturnsEmpty)
{
    auto result = s_registry.callTool("list_events", ToolContext{s_session, s_diffSession},
        {{"filter", "zzz_no_match_zzz"}});
    ASSERT_TRUE(result.is_array());
    EXPECT_EQ(result.size(), 0u);
}

// -- goto_event ---------------------------------------------------------------

TEST_F(RenderdocToolTest, GotoEvent_ValidId)
{
    EXPECT_NO_THROW(
        s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", s_firstDrawEventId}}));
}

// goto_event with an invalid ID: RenderDoc's SetFrameEvent does not throw for
// out-of-range IDs (it silently clamps), so we just verify the call succeeds.
TEST_F(RenderdocToolTest, GotoEvent_InvalidId_NoThrow)
{
    EXPECT_NO_THROW(
        s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", 999999}}));
    // Restore position
    s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", s_firstDrawEventId}});
}

// -- list_draws ---------------------------------------------------------------

TEST_F(RenderdocToolTest, ListDraws_HasCorrectFields)
{
    auto result = s_registry.callTool("list_draws", ToolContext{s_session, s_diffSession}, json::object());
    ASSERT_GT(result["draws"].size(), 0u);
    auto& draw = result["draws"][0];
    EXPECT_TRUE(draw.contains("eventId"));
    EXPECT_TRUE(draw.contains("name"));
    EXPECT_TRUE(draw.contains("flags"));
    EXPECT_TRUE(draw.contains("numIndices"));
    EXPECT_TRUE(draw.contains("numInstances"));
}

TEST_F(RenderdocToolTest, ListDraws_FilterNoMatch_ReturnsEmpty)
{
    auto result = s_registry.callTool("list_draws", ToolContext{s_session, s_diffSession},
        {{"filter", "zzz_no_match_zzz"}});
    EXPECT_EQ(result["draws"].size(), 0u);
}

// -- get_draw_info ------------------------------------------------------------

TEST_F(RenderdocToolTest, GetDrawInfo_ValidId)
{
    auto result = s_registry.callTool("get_draw_info", ToolContext{s_session, s_diffSession},
        {{"eventId", s_firstDrawEventId}});
    EXPECT_EQ(result["eventId"], s_firstDrawEventId);
    EXPECT_TRUE(result.contains("name"));
}

TEST_F(RenderdocToolTest, GetDrawInfo_InvalidId_Throws)
{
    EXPECT_THROW(
        s_registry.callTool("get_draw_info", ToolContext{s_session, s_diffSession}, {{"eventId", 999999}}),
        std::exception);
}

// -- get_pipeline_state -------------------------------------------------------

TEST_F(RenderdocToolTest, GetPipelineState_ReturnsApiField)
{
    auto result = s_registry.callTool("get_pipeline_state", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("api"));
}

TEST_F(RenderdocToolTest, GetPipelineState_WithEventId)
{
    auto result = s_registry.callTool("get_pipeline_state", ToolContext{s_session, s_diffSession},
        {{"eventId", s_firstDrawEventId}});
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("api"));

    // Viewport depth range must be populated (vkcube uses standard 0..1 depth)
    if (result.contains("viewports") && result["viewports"].is_array()
        && !result["viewports"].empty()) {
        auto& vp0 = result["viewports"][0];
        EXPECT_DOUBLE_EQ(vp0.value("maxDepth", 0.0), 1.0)
            << "maxDepth should be 1.0, not the default 0.0";
        EXPECT_GE(vp0.value("width", 0.0), 1.0)
            << "viewport width should be positive";
    }

    // Render target info should have width/height populated
    if (result.contains("renderTargets") && result["renderTargets"].is_array()
        && !result["renderTargets"].empty()) {
        auto& rt0 = result["renderTargets"][0];
        EXPECT_GT(rt0.value("width", 0u), 0u)
            << "render target width should be populated";
        EXPECT_GT(rt0.value("height", 0u), 0u)
            << "render target height should be populated";
    }
}

// -- get_bindings -------------------------------------------------------------

TEST_F(RenderdocToolTest, GetBindings_ReturnsData)
{
    auto result = s_registry.callTool("get_bindings", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("api"));
    EXPECT_TRUE(result.contains("stages"));
}

// -- get_shader ---------------------------------------------------------------

TEST_F(RenderdocToolTest, GetShader_ReturnsDisassembly)
{
    // Navigate to first draw to ensure a VS is bound
    s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", s_firstDrawEventId}});
    auto result = s_registry.callTool("get_shader", ToolContext{s_session, s_diffSession},
        {{"stage", "vs"}, {"mode", "disasm"}});
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("disassembly"));
    EXPECT_TRUE(result.contains("entryPoint"));
}

TEST_F(RenderdocToolTest, GetShader_UnboundStage_Throws)
{
    // Geometry shader likely not bound in vkcube - should throw
    s_registry.callTool("goto_event", ToolContext{s_session, s_diffSession}, {{"eventId", s_firstDrawEventId}});
    EXPECT_THROW(
        s_registry.callTool("get_shader", ToolContext{s_session, s_diffSession}, {{"stage", "gs"}, {"mode", "disasm"}}),
        std::exception);
}

// -- list_shaders -------------------------------------------------------------

TEST_F(RenderdocToolTest, ListShaders_ReturnsData)
{
    auto result = s_registry.callTool("list_shaders", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("shaders"));
    EXPECT_TRUE(result.contains("count"));
}

// -- search_shaders -----------------------------------------------------------

TEST_F(RenderdocToolTest, SearchShaders_FindsMatch)
{
    auto result = s_registry.callTool("search_shaders", ToolContext{s_session, s_diffSession},
        {{"pattern", "main"}});
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("matches"));
    EXPECT_TRUE(result.contains("count"));
}

TEST_F(RenderdocToolTest, SearchShaders_NoMatch_ReturnsEmptyMatches)
{
    auto result = s_registry.callTool("search_shaders", ToolContext{s_session, s_diffSession},
        {{"pattern", "zzz_absolutely_no_match_zzz"}});
    EXPECT_TRUE(result.contains("matches"));
    EXPECT_EQ(result["matches"].size(), 0u);
    EXPECT_EQ(result["count"].get<int>(), 0);
}

// -- get_capture_info ---------------------------------------------------------

TEST_F(RenderdocToolTest, GetCaptureInfo_ReturnsMetadata)
{
    auto result = s_registry.callTool("get_capture_info", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("api"));
    EXPECT_TRUE(result.contains("totalEvents"));
    EXPECT_TRUE(result.contains("totalDraws"));
}

// -- get_stats ----------------------------------------------------------------

TEST_F(RenderdocToolTest, GetStats_ReturnsData)
{
    auto result = s_registry.callTool("get_stats", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("perPass"));
    EXPECT_TRUE(result.contains("topDraws"));
    EXPECT_TRUE(result.contains("largestResources"));
}

// -- list_resources -----------------------------------------------------------

TEST_F(RenderdocToolTest, ListResources_ReturnsNonEmpty)
{
    auto result = s_registry.callTool("list_resources", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("resources"));
    EXPECT_GT(result["resources"].size(), 0u);
}

// -- get_resource_info --------------------------------------------------------

TEST_F(RenderdocToolTest, GetResourceInfo_InvalidId_Throws)
{
    EXPECT_THROW(
        s_registry.callTool("get_resource_info", ToolContext{s_session, s_diffSession},
            {{"resourceId", "ResourceId::0"}}),
        std::exception);
}

// -- list_passes --------------------------------------------------------------

TEST_F(RenderdocToolTest, ListPasses_ReturnsList)
{
    auto result = s_registry.callTool("list_passes", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("passes"));
    EXPECT_TRUE(result.contains("count"));
}

// -- get_pass_info ------------------------------------------------------------

TEST_F(RenderdocToolTest, GetPassInfo_ValidEventId)
{
    // Use the first draw event ID - get_pass_info finds by event ID in the
    // root action tree. It may not be a pass marker, but it will still find
    // the action (even though it may have no children). We test it doesn't throw.
    auto passes = s_registry.callTool("list_passes", ToolContext{s_session, s_diffSession}, json::object());
    if(passes["passes"].size() > 0)
    {
        uint32_t passEid = passes["passes"][0]["eventId"].get<uint32_t>();
        auto result = s_registry.callTool("get_pass_info", ToolContext{s_session, s_diffSession},
            {{"eventId", passEid}});
        EXPECT_FALSE(result.empty());
        EXPECT_TRUE(result.contains("name"));
    }
    else
    {
        // vkcube might not have marker-delimited passes; just verify first draw works
        auto result = s_registry.callTool("get_pass_info", ToolContext{s_session, s_diffSession},
            {{"eventId", s_firstDrawEventId}});
        EXPECT_FALSE(result.empty());
    }
}

TEST_F(RenderdocToolTest, GetPassInfo_InvalidEventId_Throws)
{
    EXPECT_THROW(
        s_registry.callTool("get_pass_info", ToolContext{s_session, s_diffSession}, {{"eventId", 999999}}),
        std::exception);
}

// -- export_render_target -----------------------------------------------------

namespace {
struct ExportDirectory {
    fs::path path = fs::temp_directory_path() / ("fusion-export-" + std::to_string(std::random_device{}()));
    ExportDirectory() {
        if (!fs::create_directory(path)) throw std::runtime_error("Cannot reserve test directory");
    }
    ~ExportDirectory() { std::error_code ec; fs::remove_all(path, ec); }
};

std::string readExport(const fs::path& file) {
    std::ifstream in(file, std::ios::binary);
    return std::string(std::istreambuf_iterator<char>(in), {});
}
}

TEST_F(RenderdocToolTest, ExportRenderTarget_CreatesPNG)
{
    ExportDirectory dir;
    auto result = s_registry.callTool("export_render_target", ToolContext{s_session, s_diffSession},
        {{"eventId", s_firstDrawEventId}, {"outputDir", dir.path.u8string()}});
    auto file = dir.path / "rt_11_0.png";
    ASSERT_EQ(result.at("path"), file.u8string());
    EXPECT_EQ(readExport(file).substr(1, 3), "PNG");
}

TEST_F(RenderdocToolTest, ExportTexture_InvalidResourceId_Throws)
{
    ExportDirectory dir;
    EXPECT_THROW(s_registry.callTool("export_texture", ToolContext{s_session, s_diffSession},
        {{"resourceId", "ResourceId::0"}, {"outputDir", dir.path.u8string()}}), std::exception);
    EXPECT_TRUE(fs::is_empty(dir.path));
}

TEST_F(RenderdocToolTest, ExportBuffer_InvalidResourceId_NoFile)
{
    ExportDirectory dir;
    for (const auto& rid : {"ResourceId::0", "ResourceId::102junk", "ResourceId::-1"}) {
        EXPECT_THROW(s_registry.callTool("export_buffer", ToolContext{s_session, s_diffSession},
            {{"resourceId", rid}, {"outputDir", dir.path.u8string()}}), std::exception);
        EXPECT_TRUE(fs::is_empty(dir.path));
    }
}

TEST_F(RenderdocToolTest, ExportBuffer_ExactRangeAndNoOverwrite)
{
    ExportDirectory dir;
    auto file = dir.path / "out.bin";
    auto run = [&](json offset, json size) {
        return s_registry.callTool("export_buffer", ToolContext{s_session, s_diffSession},
            {{"resourceId", "ResourceId::102"}, {"eventId", 11}, {"outputPath", file.u8string()},
             {"offset", offset}, {"size", size}});
    };
    for (json value : json::array({-1, 0.5, true, "1", nullptr, UINT64_MAX, 1e25})) {
        EXPECT_THROW(run(value, 0), std::exception);
        EXPECT_THROW(run(0, value), std::exception);
    }
    EXPECT_THROW(run(1214, 4), std::exception);
    EXPECT_THROW(run(1217, 0), std::exception);
    ASSERT_TRUE(fs::is_empty(dir.path));
    ASSERT_EQ(run(0, 0).at("byteSize"), 1216);
    const auto reference = readExport(file);
    ASSERT_EQ(reference.size(), 1216u);
    EXPECT_THROW(run(0, 2), renderdoc::core::CoreError);
    EXPECT_EQ(readExport(file), reference);
    fs::remove(file);
    EXPECT_EQ(run(1214, 0).at("byteSize"), 2);
    EXPECT_EQ(readExport(file), reference.substr(1214));
    fs::remove(file);
    EXPECT_EQ(run(1216, 0).at("byteSize"), 0);
    EXPECT_EQ(fs::file_size(file), 0u);
}

TEST_F(RenderdocToolTest, ExportInvalidEvents_KeepReplayState)
{
    ExportDirectory dir;
    auto run = [&](const std::string& tool, json args) {
        args["outputDir"] = dir.path.u8string();
        return s_registry.callTool(tool, ToolContext{s_session, s_diffSession}, args);
    };
    auto rt = run("export_render_target", {{"eventId", 11}});
    auto file = fs::u8path(rt.at("path").get<std::string>());
    auto reference = readExport(file);
    ASSERT_FALSE(reference.empty());
    fs::remove(file);
    for (auto tool : {"export_buffer", "export_texture", "export_render_target"}) {
        json args = {{"resourceId", tool == std::string("export_buffer") ? json("ResourceId::102") : rt.at("resourceId")}};
        for (auto value : json::array({4294967307ULL, 0, -1, 999999, UINT32_MAX, 4294967296ULL,
                                       UINT64_MAX, 11.0, "11", true, nullptr})) {
            SCOPED_TRACE(std::string(tool) + value.dump());
            args["eventId"] = value;
            EXPECT_THROW(run(tool, args), std::exception);
            ASSERT_EQ(s_session.currentEventId(), 11u);
            ASSERT_TRUE(fs::is_empty(dir.path));
        }
    }
    run("export_render_target", json::object());
    EXPECT_EQ(readExport(file), reference);
}

TEST_F(RenderdocToolTest, ExportTexture_DdsDefaultAndExplicitZero)
{
    ExportDirectory dir;
    auto run = [&](const std::string& tool, json args) {
        args["outputDir"] = dir.path.u8string();
        return s_registry.callTool(tool, ToolContext{s_session, s_diffSession}, args);
    };
    auto rt = run("export_render_target", {{"eventId", 11}});
    json args = {{"resourceId", rt.at("resourceId")}, {"format", "DDS"}};
    EXPECT_THROW(run("export_buffer", args), renderdoc::core::CoreError);
    auto result = run("export_texture", args);
    auto file = fs::u8path(result.at("path").get<std::string>());
    const auto reference = readExport(file);
    EXPECT_EQ(reference.substr(0, 4), "DDS ");
    EXPECT_THROW(run("export_texture", args), renderdoc::core::CoreError);
    EXPECT_EQ(readExport(file), reference);
    fs::remove(file);
    args["mip"] = 0;
    args["layer"] = 0;
    run("export_texture", args);
    EXPECT_EQ(readExport(file), reference);
}

// -- get_log ------------------------------------------------------------------

TEST_F(RenderdocToolTest, GetLog_ReturnsMessages)
{
    auto result = s_registry.callTool("get_log", ToolContext{s_session, s_diffSession}, json::object());
    EXPECT_FALSE(result.empty());
    EXPECT_TRUE(result.contains("messages"));
    EXPECT_TRUE(result.contains("count"));
}
