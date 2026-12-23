#pragma once
#include "core/errors.h"
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <optional>

namespace renderdoc::core::export_io {

// Own the temporary name from exclusive creation until no-replace publication.
class PendingFile {
public:
    PendingFile(const std::filesystem::path& destination, const std::string& extension);
    ~PendingFile();
    PendingFile(const PendingFile&) = delete;
    PendingFile& operator=(const PendingFile&) = delete;
    FILE* stream() const { return handle; }
    const std::filesystem::path& path() const { return temporary; }
    void close();
    uint64_t publish(std::optional<uint64_t> expected = std::nullopt);
private:
    std::filesystem::path target, temporary;
    FILE* handle = nullptr;
};

constexpr uint64_t chunkSize = 8ULL * 1024 * 1024;

template<typename Reader, typename Writer = decltype(&std::fwrite)>
void writeBuffer(const std::filesystem::path& path, uint64_t offset, uint64_t length,
                 Reader read, Writer write = &std::fwrite) {
    PendingFile file(path, ".bin");
    for (uint64_t done = 0; done < length; ) {
        const size_t count = static_cast<size_t>(std::min(chunkSize, length - done));
        const auto block = read(offset + done, count);
        if (block.size() != count)
            throw CoreError(CoreError::Code::ExportFailed, "Short buffer read");
        if (write(block.data(), 1, count, file.stream()) != count)
            throw CoreError(CoreError::Code::ExportFailed, "Buffer write failed");
        done += count;
    }
    file.close();
    file.publish(length);
}

inline int32_t subresource(std::optional<uint32_t> index, bool dds) {
    if (!index) return dds ? -1 : 0;
    if (*index > INT32_MAX) throw CoreError(CoreError::Code::ExportFailed, "Subresource index too large");
    return static_cast<int32_t>(*index);
}

} // namespace renderdoc::core::export_io
