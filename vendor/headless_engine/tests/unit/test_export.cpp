#include <gtest/gtest.h>
#include "core/export_io.h"
#include <fstream>
#include <random>
#include <vector>

namespace fs = std::filesystem;
using namespace renderdoc::core;
using namespace renderdoc::core::export_io;

class ExportIO : public testing::Test {
protected:
    fs::path dir = fs::temp_directory_path() / ("fusion-io-" + std::to_string(std::random_device{}()));
    fs::path file = dir / "out.bin";
    void SetUp() override { ASSERT_TRUE(fs::create_directory(dir)); }
    void TearDown() override { std::error_code ec; fs::remove_all(dir, ec); }
};

TEST_F(ExportIO, ExactChunkBoundaries) {
    for (auto length : {chunkSize - 1, chunkSize, chunkSize + 1, chunkSize * 3 + 123}) {
        uint64_t next = 17;
        writeBuffer(file, next, length, [&](uint64_t offset, uint64_t count) {
            EXPECT_EQ(offset, next);
            EXPECT_EQ(count, std::min(chunkSize, length + 17 - next));
            std::vector<unsigned char> data(count);
            for (size_t i = 0; i < count; ++i) data[i] = (offset + i) % 251;
            next += count;
            return data;
        });
        EXPECT_EQ(next, 17 + length);
        ASSERT_EQ(fs::file_size(file), length);
        std::ifstream in(file, std::ios::binary);
        std::vector<unsigned char> actual(65536), expected(actual.size());
        for (uint64_t i = 0; i < length; i += actual.size()) {
            size_t n = std::min<uint64_t>(actual.size(), length - i);
            for (size_t k = 0; k < n; ++k) expected[k] = (17 + i + k) % 251;
            ASSERT_TRUE(in.read(reinterpret_cast<char*>(actual.data()), n));
            ASSERT_TRUE(std::equal(actual.begin(), actual.begin() + n, expected.begin()));
        }
        in.close();
        fs::remove(file);
    }
}

TEST_F(ExportIO, ShortReadAndWriteFailureCanRetry) {
    auto read = [](uint64_t, uint64_t n) { return std::vector<char>(n, 'x'); };
    EXPECT_THROW(writeBuffer(file, 0, 16, [](uint64_t, uint64_t) { return std::vector<char>(4); }), CoreError);
    EXPECT_TRUE(fs::is_empty(dir));
    EXPECT_THROW(writeBuffer(file, 0, 16, read, [](const void*, size_t, size_t, FILE*) { return 0u; }), CoreError);
    EXPECT_TRUE(fs::is_empty(dir));
    writeBuffer(file, 0, 16, read);
    EXPECT_EQ(fs::file_size(file), 16u);
}

TEST_F(ExportIO, NoReplaceAtPublish) {
    {
        PendingFile pending(file, ".bin");
        pending.close();
        std::ofstream(file) << "original";
        EXPECT_THROW(pending.publish(0), CoreError);
    }
    EXPECT_EQ(fs::file_size(file), 8u);
    EXPECT_EQ(std::distance(fs::directory_iterator(dir), fs::directory_iterator()), 1);
}

TEST(ExportSelection, IndependentDefaults) {
    EXPECT_EQ(subresource({}, true), -1);
    EXPECT_EQ(subresource(0, true), 0);
    EXPECT_EQ(subresource(2, true), 2);
    EXPECT_EQ(subresource({}, false), 0);
    EXPECT_THROW(subresource(UINT32_MAX, true), CoreError);
}
