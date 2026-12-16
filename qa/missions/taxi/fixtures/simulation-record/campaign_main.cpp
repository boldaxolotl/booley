#include "Vcampaign_tb.h"
#include "verilated.h"

#include <chrono>
#include <cstddef>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

namespace {

volatile unsigned char memory_touch_sink = 0;

std::string selected_test(int argc, char **argv) {
    constexpr const char *prefix = "+test=";
    for (int index = 1; index < argc; ++index) {
        std::string argument(argv[index]);
        if (argument.rfind(prefix, 0) == 0) {
            return argument.substr(std::char_traits<char>::length(prefix));
        }
    }
    return "";
}

void exercise_parallel_attempt(const std::string &test) {
    if (test.rfind("slow-", 0) != 0) {
        return;
    }
    // Hold ~384 MiB of resident memory across the sleep so memory-based
    // queueing works under a safe [sandbox].memory floor (>= 1536m).
    constexpr std::size_t kBufferBytes = 384ULL * 1024ULL * 1024ULL;
    constexpr std::size_t kPageBytes = 4096ULL;
    std::vector<unsigned char> buffer(kBufferBytes, 0);
    for (std::size_t offset = 0; offset < kBufferBytes; offset += kPageBytes) {
        buffer[offset] = static_cast<unsigned char>((offset / kPageBytes) & 0xffU);
    }
    std::ofstream marker("qa-shared-name.txt", std::ios::trunc);
    marker << test << '\n';
    marker.close();
    std::this_thread::sleep_for(std::chrono::milliseconds(2000));
    memory_touch_sink = buffer[kBufferBytes - kPageBytes];
}

}  // namespace

int main(int argc, char **argv) {
    Verilated::commandArgs(argc, argv);
    exercise_parallel_attempt(selected_test(argc, argv));
    Vcampaign_tb top;
    while (!Verilated::gotFinish()) {
        top.eval();
        Verilated::timeInc(1);
    }
    top.final();
    return 0;
}
