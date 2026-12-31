// repo: littlefs-project/littlefs 6cb4e86540eca0d9ba62500a298385c9d863c8be
// sources: lfs.c lfs_util.c
// include: .
// flags: -DLFS_NO_DEBUG -DLFS_NO_WARN -DLFS_NO_ERROR -DLFS_NO_ASSERT
#include "real.h"
#include "lfs.h"
static uint8_t disk[64][512]; static lfs_t fs; static lfs_file_t file; static lfs_dir_t dir; static char big[1500], back[1500];
static int disk_read(const struct lfs_config *c, lfs_block_t b, lfs_off_t o, void *to, lfs_size_t n) { memcpy(to, disk[b] + o, n); return 0; }
static int disk_prog(const struct lfs_config *c, lfs_block_t b, lfs_off_t o, const void *from, lfs_size_t n) { memcpy(disk[b] + o, from, n); return 0; }
static int disk_erase(const struct lfs_config *c, lfs_block_t b) { memset(disk[b], 0xff, 512); return 0; }
static int disk_sync(const struct lfs_config *c) { return 0; }
static const struct lfs_config config = {.read = disk_read, .prog = disk_prog, .erase = disk_erase, .sync = disk_sync,
  .read_size = 16, .prog_size = 16, .block_size = 512, .block_count = 64, .cache_size = 64, .lookahead_size = 16, .block_cycles = 20};
void t_format(void) { check(!lfs_format(&fs, &config)); }
void t_mount(void) { check(!lfs_mount(&fs, &config)); }
void t_open(void) { check(!lfs_file_open(&fs, &file, "a.txt", LFS_O_RDWR | LFS_O_CREAT)); }
void t_write(void) { memset(big, 'x', 1500); check(lfs_file_write(&fs, &file, big, 1500) == 1500); }
void t_seek(void) { check(!lfs_file_seek(&fs, &file, 0, LFS_SEEK_SET)); }
void t_read(void) { check(lfs_file_read(&fs, &file, back, 1500) == 1500 && back[1400] == 'x'); }
void t_close(void) { check(!lfs_file_close(&fs, &file)); }
void t_mkdir(void) { check(!lfs_mkdir(&fs, "d")); }
void t_rename(void) { check(!lfs_rename(&fs, "a.txt", "d/b.txt")); }
void t_list(void) { struct lfs_info info; int n = 0; lfs_dir_open(&fs, &dir, "/"); while (lfs_dir_read(&fs, &dir, &info) > 0) n++; lfs_dir_close(&fs, &dir); check(n == 3); }
void t_churn(void) { for (int i = 0; i < 40; i++) { char name[8] = {'f', 'a' + i % 9}; lfs_file_open(&fs, &file, name, LFS_O_WRONLY | LFS_O_CREAT); lfs_file_write(&fs, &file, big, i * 7); check(!lfs_file_close(&fs, &file)); } }
void t_remove(void) { check(!lfs_remove(&fs, "d/b.txt")); }
void t_unmount(void) { check(!lfs_unmount(&fs)); }
