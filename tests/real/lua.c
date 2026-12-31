// repo: lua/lua febad3d2559631411aaa9916597617ed5a76a185
// sources: *.c
// without: onelua.c ltests.c lua.c
// include: .
#include "real.h"
#include "lua.h"
#include "lualib.h"
#include "lauxlib.h"
static lua_State *L;
static int run(const char *text) { return luaL_loadstring(L, text) || lua_pcall(L, 0, 0, 0); }
void t_open(void) { L = luaL_newstate(); luaL_requiref(L, "_G", luaopen_base, 1); luaL_requiref(L, "string", luaopen_string, 1); luaL_requiref(L, "table", luaopen_table, 1); check(L); }
void t_loop(void) { check(!run("local s=0 for i=1,100 do s=s+i*i end assert(s==338350)")); }
void t_recursion(void) { check(!run("local function f(n) if n<2 then return n end return f(n-1)+f(n-2) end assert(f(12)==144)")); }
void t_strings(void) { check(!run("assert(string.format('%5.2f %s',3.14159,'x')==' 3.14 x') assert(('hello world'):gsub('o','0')=='hell0 w0rld')")); }
void t_sort(void) { check(!run("local t={5,3,9,1} table.sort(t,function(a,b) return a>b end) assert(t[1]==9 and t[4]==1)")); }
void t_error(void) { check(run("error('oops')")); }
void t_collect(void) { lua_gc(L, LUA_GCCOLLECT); lua_close(L); }
