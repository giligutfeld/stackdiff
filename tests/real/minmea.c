// repo: kosma/minmea 6d404a7bfccc61f49ea93159b2c938ccc9b44718
// sources: minmea.c
// include: .
// flags: -Dtimegm=mktime
#include "real.h"
#include "minmea.h"
static union { struct minmea_sentence_rmc rmc; struct minmea_sentence_gga gga; struct minmea_sentence_gsv gsv; } u;
void t_check(void) { check(minmea_check("$GPRMC,081836,A,3751.65,S,14507.36,E,000.0,360.0,130998,011.3,E*62", true)); }
void t_rmc(void) { check(minmea_parse_rmc(&u.rmc, "$GPRMC,081836,A,3751.65,S,14507.36,E,000.0,360.0,130998,011.3,E*62")); }
void t_time(void) { struct timespec t; check(!minmea_gettime(&t, &u.rmc.date, &u.rmc.time)); }
void t_gga(void) { check(minmea_parse_gga(&u.gga, "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47")); }
void t_gsv(void) { check(minmea_parse_gsv(&u.gsv, "$GPGSV,3,3,11,22,42,067,42,24,14,311,43,27,05,244,00,,,,*4D")); }
