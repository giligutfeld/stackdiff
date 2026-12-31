// repo: DaveGamble/cJSON 6d9f2443ab071f86e5d9b43025a40929ec41c46c
// sources: cJSON.c
// include: .
#include "real.h"
#include "cJSON.h"
static cJSON *root, *copy; static char *text; static char packed[100] = "{ \"a\" : [ 1 , 2 ] }";
void t_parse(void) { root = cJSON_Parse("{\"name\":\"x\\u00e9\",\"list\":[1,2.5,{\"deep\":[true,null]}],\"n\":-1e3}"); check(root); }
void t_get(void) { check(cJSON_GetObjectItemCaseSensitive(root, "n")->valuedouble == -1000); }
void t_print(void) { text = cJSON_PrintUnformatted(root); check(text && strlen(text) > 40); }
void t_duplicate(void) { copy = cJSON_Duplicate(root, 1); check(copy); }
void t_compare(void) { check(cJSON_Compare(root, copy, 1)); }
void t_minify(void) { cJSON_Minify(packed); check(!strcmp(packed, "{\"a\":[1,2]}")); }
void t_add(void) { check(cJSON_AddNumberToObject(root, "added", 4)); }
void t_delete(void) { cJSON_Delete(root); cJSON_Delete(copy); }
