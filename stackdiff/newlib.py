"""Where newlib's own function pointers lead.

newlib sets these pointers itself; anyone else has to go through the installers
listed here. Read from the sources of newlib 3.3, 4.1, 4.3, 4.5 and 4.6.
"""

from typing import NamedTuple


class Pointer(NamedTuple):
    targets: tuple[str, ...]
    installers: tuple[str, ...] = ()  # functions that can make it point elsewhere
    optional: tuple[str, ...] = ()  # targets that only some builds of newlib have


_STREAM = tuple(prefix.format(name) for name in ("funopen", "fopencookie", "fmemopen", "open_memstream",
                                                 "open_wmemstream", "fopen64", "fdopen64", "freopen64")
                for prefix in ("{}", "_{}_r"))
_LOCALE = "setlocale", "_setlocale_r", "newlocale", "_newlocale_r"
_WIDE = "__utf8_mbtowc", "__utf8_wctomb"

_walk = Pointer(("_fflush_r", "_fclose_r"), (), ("lflush", "__fp_lock", "__fp_unlock"))
_print = Pointer(("__sfputs_r", "__ssputs_r"))
_scan = Pointer(("__srefill_r", "__ssrefill_r", "_ungetc_r", "_sungetc_r", "_strtol_r", "_strtoul_r",
                 "__ascii_mbtowc"), _LOCALE, _WIDE)
_scanner = _scan._replace(optional=("_scanf_chars", "_scanf_i", "_scanf_float", *_WIDE))
_convert = Pointer(("__ascii_mbtowc", "__ascii_wctomb"), _LOCALE, _WIDE)
_signal = Pointer((), ("signal", "_signal_r"))

# __sbprintf prints to a buffered copy of the stream, which does not come back to it. __assert_func
# prints only strings and integers, and those paths have no assertions.
AT_MOST_ONCE = "__sbprintf", "__sbwprintf", "__assert_func"

ASSERT = "__assert_func"  # what a failed assert() calls

# Deep functions of the maths library that ordinary arguments never reach: the largest angle, in
# radians, that sin, cos and tan handle without them (2^7 and 2^19 times pi/2).
LARGE_ANGLES = {"__kernel_rem_pio2f": 201, "__kernel_rem_pio2": 823_549}

POINTERS = {
    "__sflush_r": Pointer(("__swrite", "__sseek"), _STREAM),
    "__sfvwrite_r": Pointer(("__swrite",), _STREAM),
    "__srefill_r": Pointer(("__sread",), _STREAM, ("lflush",)),
    "_fclose_r": Pointer(("__sclose",), _STREAM),
    "_fseeko_r": Pointer(("__sseek",), _STREAM),
    "_ftello_r": Pointer(("__sseek",), _STREAM),
    **dict.fromkeys(("_fwalk", "_fwalk_reent", "_fwalk_sglue"), _walk),
    **dict.fromkeys(("_printf_common", "_printf_i", "_printf_float"), _print),
    **dict.fromkeys(("_scanf_chars", "_scanf_i", "_scanf_float"), _scan),
    **dict.fromkeys(("__svfscanf_r", "__svfiscanf_r", "__ssvfscanf_r", "__ssvfiscanf_r"), _scanner),
    **dict.fromkeys(("_mbtowc_r", "_wctomb_r", "_mbrtowc_r", "mbrtowc", "_wcrtomb_r", "wcrtomb", "btowc", "wctob",
                     "_vfprintf_r", "_vfiprintf_r", "_svfprintf_r", "_svfiprintf_r"), _convert),
    **dict.fromkeys(("raise", "_raise_r", "__sigtramp", "__sigtramp_r"), _signal),
}
