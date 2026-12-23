#include "core/export_io.h"
#include <cerrno>
#include <random>
#include <utility>
#ifdef _WIN32
#define NOMINMAX
#include <windows.h>
#endif

namespace fs = std::filesystem;
namespace renderdoc::core::export_io {

PendingFile::PendingFile(const fs::path& dest, const std::string& ext) : target(dest) {
    if (fs::exists(target))
        throw CoreError(CoreError::Code::ExportFailed, "OUTPUT_EXISTS: destination already exists");
    std::random_device random;
    for (int attempt = 0; attempt < 8; ++attempt) {
        temporary = target.parent_path() / (".fusion-" + std::to_string(random()) + "-" +
                                           std::to_string(random()) + ext);
#ifdef _WIN32
        handle = _wfopen(temporary.c_str(), L"wbx");
#else
        handle = std::fopen(temporary.c_str(), "wbx");
#endif
        if (handle) return;
        if (errno != EEXIST) break;
    }
    throw CoreError(CoreError::Code::ExportFailed, "Cannot create temporary export file");
}

PendingFile::~PendingFile() {
    if (handle) std::fclose(handle);
    std::error_code ignored;
    if (!temporary.empty()) fs::remove(temporary, ignored);
}

void PendingFile::close() {
    if (handle && std::fclose(std::exchange(handle, nullptr)) != 0)
        throw CoreError(CoreError::Code::ExportFailed, "Failed to close export file");
}

uint64_t PendingFile::publish(std::optional<uint64_t> expected) {
    close();
    std::error_code ec;
    const auto bytes = fs::file_size(temporary, ec);
    if (ec || (expected ? bytes != *expected : bytes == 0))
        throw CoreError(CoreError::Code::ExportFailed, "Unexpected export size");
#ifdef _WIN32
    // MoveFileW never replaces a destination. Both names are in the same directory.
    if (MoveFileW(temporary.c_str(), target.c_str()))
        temporary.clear();
    else
        ec = std::error_code(GetLastError(), std::system_category());
#else
    // rename(2) replaces an existing target. Link first and drop our name in ~PendingFile.
    fs::create_hard_link(temporary, target, ec);
#endif
    if (ec == std::errc::file_exists)
        throw CoreError(CoreError::Code::ExportFailed, "OUTPUT_EXISTS: destination already exists");
    if (ec) throw CoreError(CoreError::Code::ExportFailed, "Cannot publish export file");
    return bytes;
}

} // namespace renderdoc::core::export_io
