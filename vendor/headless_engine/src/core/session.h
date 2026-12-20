#pragma once

#include "core/types.h"
#include "core/shader_edit.h"
#include <string>
#include <unordered_map>
#include <vector>

// Forward declarations from RenderDoc
struct ICaptureFile;
struct IReplayController;

namespace renderdoc::core {

struct CachedTextureDescription {
    uint32_t width = 0;
    uint32_t height = 0;
};

class Session {
public:
    Session();
    ~Session();

    Session(const Session&) = delete;
    Session& operator=(const Session&) = delete;

    // Public API
    CaptureInfo open(const std::string& path);
    void close();
    SessionStatus status() const;
    bool isOpen() const;
    void ensureReplayInitialized();

    // Internal accessors for other core modules.
    // Convention: mcp/cli layers should NOT call these directly.
    IReplayController* controller() const;
    ICaptureFile* captureFile() const;
    uint32_t currentEventId() const;
    void setFrameEvent(uint32_t eventId, bool force = false) const;
    void markReplayDirty() const { m_replayDirty = true; }
    const std::unordered_map<uint64_t, CachedTextureDescription>& texturesById() const;
    const std::unordered_map<uint64_t, std::string>& resourceNamesById() const;
    const std::vector<PassRange>& cachedPassRanges() const;
    const std::string& capturePath() const;
    std::string exportDir() const;
    ShaderEditState& shaderEditState();
    const ShaderEditState& shaderEditState() const;

private:
    friend EventInfo gotoEvent(Session& session, uint32_t eventId);
    friend std::vector<PassRange> enumeratePassRanges(const Session& session);

    void setCurrentEventId(uint32_t eid);
    void closeCurrent();

    ICaptureFile* m_captureFile = nullptr;
    IReplayController* m_controller = nullptr;
    mutable uint32_t m_currentEventId = 0;
    mutable bool m_replayDirty = true;
    mutable std::unordered_map<uint64_t, CachedTextureDescription> m_texturesById;
    mutable std::unordered_map<uint64_t, std::string> m_resourceNamesById;
    mutable bool m_passRangesLoaded = false;
    mutable std::vector<PassRange> m_passRanges;
    std::string m_capturePath;
    bool m_replayInitialized = false;
    uint32_t m_totalEvents = 0;
    GraphicsApi m_api = GraphicsApi::Unknown;
    ShaderEditState m_shaderEditState;
};

} // namespace renderdoc::core
