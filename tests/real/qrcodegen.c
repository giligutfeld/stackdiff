// repo: nayuki/QR-Code-generator 9a217d443937f60cc56c1458c39a211d7f2d3af5
// sources: c/qrcodegen.c
// include: c
#include "real.h"
#include "qrcodegen.h"
static uint8_t code[qrcodegen_BUFFER_LEN_FOR_VERSION(10)], temp[sizeof code];
void t_text(void) { check(qrcodegen_encodeText("https://github.com/giligutfeld/stackdiff", temp, code, qrcodegen_Ecc_MEDIUM, 1, 10, qrcodegen_Mask_AUTO, 1)); }
void t_binary(void) { memset(temp, 0xc3, 60); check(qrcodegen_encodeBinary(temp, 60, code, qrcodegen_Ecc_LOW, 1, 10, qrcodegen_Mask_3, 0)); }
void t_segments(void) { static uint8_t room[60]; struct qrcodegen_Segment s = qrcodegen_makeNumeric("0123456789", room); check(qrcodegen_encodeSegments(&s, 1, qrcodegen_Ecc_HIGH, temp, code)); }
void t_module(void) { check(qrcodegen_getModule(code, 0, 0)); }
