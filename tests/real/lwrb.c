// repo: MaJerle/lwrb 21e8b47fee02aed5d010139e481b4a33776bd9ce
// sources: lwrb/src/lwrb/lwrb.c
// include: lwrb/src/include
#include "real.h"
#include "lwrb/lwrb.h"
static lwrb_t ring; static uint8_t room[17], out[20]; static lwrb_sz_t at;
void t_init(void) { check(lwrb_init(&ring, room, 17)); }
void t_write(void) { lwrb_advance(&ring, 11); lwrb_skip(&ring, 11); check(lwrb_write(&ring, "hello wrap", 10) == 10); }
void t_find(void) { check(lwrb_find(&ring, "wrap", 4, 0, &at)); }
void t_read(void) { check(lwrb_read(&ring, out, 20) == 10 && !memcmp(out, "hello wrap", 10)); }
