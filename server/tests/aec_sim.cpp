// Runs firmware/buddy/aec.h on the Mac against a pretend room: what Buddy plays comes back quieter and later,
// with some room noise. test_echo_cancel.py builds and runs it.
//   aec_sim <skipped blocks before Buddy talks> <1: still hand them over (cancel off) | 0: lose them>
#include <cstdio>
#include <cstdlib>
#include <vector>
#include "aec.h"

static int16_t noise(uint32_t i, uint32_t seed, float amp) {
  uint32_t x = (i + 1) * 2654435761u ^ seed;
  x ^= x >> 15;
  x *= 2246822519u;
  x ^= x >> 13;
  return (int16_t)(((int)(x % 20001) - 10000) / 10000.0f * amp);
}

int main(int argc, char **argv) {
  const int skipped = atoi(argv[1]), handOver = atoi(argv[2]);
  const int N = 320, QUEUE = 768, ACOUSTIC = 200, BLOCKS = 600;  // 12 s
  static int16_t refMem[AEC_REF_LEN], histMem[AEC_HIST];
  static AecPipeline aec;
  aec.attach(refMem, histMem);
  std::vector<int16_t> played;
  auto play = [&](int n, bool loud) {
    int16_t buf[1024];
    for (int i = 0; i < n; i++) {
      buf[i] = loud ? noise(played.size(), 7, 8000) : 0;
      played.push_back(buf[i]);
    }
    aec.pushRef(buf, n);
  };
  play(QUEUE, false);  // the speaker's queue is full of silence
  for (int b = 0; b < BLOCKS; b++) {
    play(N, b >= 150);  // Buddy starts talking after 3 s
    int16_t mic[N];
    for (int i = 0; i < N; i++) {
      long r = (long)b * N + i - ACOUSTIC;
      mic[i] = (int16_t)((r >= 0 ? played[r] / 10 : 0) + noise((uint32_t)b * N + i, 99, 60));
    }
    bool skip = b >= 20 && b < 20 + skipped;
    if (!skip) aec.processMic(mic, N);
    else if (handOver) aec.processMic(mic, N, false);
    aec.delayTask();
  }
  printf("lag %d erle %.1f resyncs %u\n", (int)aec.lag, aec.ec.erleDb, (unsigned)aec.resyncs);
}
