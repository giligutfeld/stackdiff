// repo: abbrev/fatfs ab992fcf2926b8a1ee3f0a8f9cefb6584174100d
// sources: source/ff.c source/ffunicode.c
// include: source
// flags: -DFF_DEFINED_BY_TEST
#include "real.h"
#include "ff.h"
#include "diskio.h"
static uint8_t disk[256][512]; static FATFS fs; static FIL file; static char big[1500], back[1500]; static UINT n;
DSTATUS disk_status(BYTE d) { return 0; }
DSTATUS disk_initialize(BYTE d) { return 0; }
DRESULT disk_read(BYTE d, BYTE *to, LBA_t s, UINT count) { memcpy(to, disk[s], count * 512); return 0; }
DRESULT disk_write(BYTE d, const BYTE *from, LBA_t s, UINT count) { memcpy(disk[s], from, count * 512); return 0; }
DRESULT disk_ioctl(BYTE d, BYTE op, void *to) { if (op == GET_SECTOR_COUNT) *(LBA_t *)to = 256; if (op == GET_BLOCK_SIZE) *(DWORD *)to = 1; return 0; }
DWORD get_fattime(void) { return 0x5a210000; }
void t_mount(void) {
  static const uint8_t boot[] = {0xeb,0xfe,0x90,'M','S','D','O','S','5','.','0',0,2,1,1,0,1,64,0,0,1,0xf8,1,0,1,0,1,0,0,0,0,0,0,0,0,0,0x80,0,0x29,1,2,3,4,
    'N','O',' ','N','A','M','E',' ',' ',' ',' ','F','A','T','1','2',' ',' ',' '};
  memset(disk, 0, sizeof disk); memcpy(disk[0], boot, sizeof boot); disk[0][510] = 0x55; disk[0][511] = 0xaa; memcpy(disk[1], "\xf8\xff\xff", 3);
  check(!f_mount(&fs, "", 1)); }
void t_open(void) { check(!f_open(&file, "A.TXT", FA_CREATE_ALWAYS | FA_WRITE | FA_READ)); }
void t_write(void) { memset(big, 'x', 1500); check(!f_write(&file, big, 1500, &n) && n == 1500); }
void t_seek(void) { check(!f_lseek(&file, 0)); }
void t_read(void) { check(!f_read(&file, back, 1500, &n) && back[1400] == 'x'); }
void t_close(void) { check(!f_close(&file)); }
void t_mkdir(void) { check(!f_mkdir("D")); }
void t_rename(void) { check(!f_rename("A.TXT", "D/B.TXT")); }
void t_stat(void) { FILINFO info; check(!f_stat("D/B.TXT", &info) && info.fsize == 1500); }
void t_unlink(void) { check(!f_unlink("D/B.TXT")); }
