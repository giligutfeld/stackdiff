// repo: FreeRTOS/coreJSON cffa492da18c890181d64462f8af63992a69d3b0
// sources: source/core_json.c
// include: source/include
#include "real.h"
#include "core_json.h"
static char text[] = "{\"foo\":\"abc\",\"bar\":{\"foo\":[1,2,{\"x\":\"xyz\"}]}}"; static char *value; static size_t length;
void t_validate(void) { check(JSON_Validate(text, sizeof text - 1) == JSONSuccess); }
void t_search(void) { check(JSON_Search(text, sizeof text - 1, "bar.foo[2].x", 12, &value, &length) == JSONSuccess && length == 3); }
void t_iterate(void) { size_t start = 0, next = 0; JSONPair_t pair; int n = 0; while (JSON_Iterate(text, sizeof text - 1, &start, &next, &pair) == JSONSuccess) n++; check(n == 2); }
