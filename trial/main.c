#include <stdint.h>
volatile uint8_t sink;
__attribute__((noinline)) static void encode(uint8_t v) {
    volatile uint8_t buf[400];
    for (unsigned i = 0; i < sizeof buf; i++) buf[i] = v;
    sink = buf[v & 63];
}
__attribute__((noinline)) static void send(uint8_t v) { encode(v); sink = v; }
int main(void) { for (;;) send(sink); }
