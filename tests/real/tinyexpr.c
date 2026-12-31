// repo: codeplea/tinyexpr d210ffcdc3cf0c5e92b6500f234dec8b317cc645
// sources: tinyexpr.c
// include: .
#include "real.h"
#include "tinyexpr.h"
static double x = 2; static te_expr *compiled;
void t_interp(void) { int error; check(te_interp("sqrt(5^2+7^2)", &error) > 8 && !error); }
void t_compile(void) { te_variable v[] = {{"x", &x}}; int error; compiled = te_compile("x*(1+x)", v, 1, &error); check(compiled); }
void t_eval(void) { check(te_eval(compiled) == 6); }
void t_free(void) { te_free(compiled); }
