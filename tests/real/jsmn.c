// repo: zserge/jsmn 25647e692c7906b96ffd2b05ca54c097948e879c
// sources:
// include: .
#include "real.h"
#include "jsmn.h"
void t_parse(void) { jsmn_parser p; jsmntok_t t[32]; const char *js = "{\"a\":[1,2,{\"b\":null}],\"c\":\"\\u0041\"}"; jsmn_init(&p); check(jsmn_parse(&p, js, strlen(js), t, 32) == 10); }
