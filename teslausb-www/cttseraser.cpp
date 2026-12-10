/*
 * MIT License
 *
 * Copyright (c) 2021 Marco Nelissen
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

/*
  Read-only fuse filesystem that erases the 'ctts' tag in mp4
  files to work around Chromium-based browsers not playing
  certain dashcam recordings.

  Build:
  g++ -o cttseraser -D_FILE_OFFSET_BITS=64 cttseraser.cpp -lstdc++ -lfuse

  To run manually:
  cttseraser <sourcedir> -f <mountpoint>
  e.g.
  cttseraser /mutable/TeslaCam -f /var/www/html/recordings
*/

#ifndef CTTS_PARSER_ONLY
#define FUSE_USE_VERSION 30
#include <fuse.h>
#include <linux/limits.h>
#include <sys/sysmacros.h>
#endif

#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#include <new>

template <size_t N>
constexpr uint32_t FOURCC(const char (&s)[N]) {
  static_assert(N == 5, "fourcc: wrong length");
  return ((uint32_t)(unsigned char)s[0] << 24) |
         ((uint32_t)(unsigned char)s[1] << 16) |
         ((uint32_t)(unsigned char)s[2] << 8) |
         ((uint32_t)(unsigned char)s[3] << 0);
}

typedef struct {
  int64_t size;        // 0 means box extends to EOF; < 0 means read/format error
  int64_t header_size; // 8 normally, 16 for 64-bit largesize boxes
  uint32_t fourcc;
} chunkinfo;

static uint64_t read_be64(const unsigned char *buf) {
  return ((uint64_t)buf[0] << 56) | ((uint64_t)buf[1] << 48) |
         ((uint64_t)buf[2] << 40) | ((uint64_t)buf[3] << 32) |
         ((uint64_t)buf[4] << 24) | ((uint64_t)buf[5] << 16) |
         ((uint64_t)buf[6] << 8) | (uint64_t)buf[7];
}

static chunkinfo get_chunk(int fd, off_t offset) {
  chunkinfo info;
  info.size = -1;
  info.header_size = 8;
  info.fourcc = 0;

  if (offset < 0) {
    return info;
  }

  unsigned char hdr[8];
  if (pread(fd, hdr, sizeof(hdr), offset) != (ssize_t)sizeof(hdr)) {
    return info;
  }

  uint32_t raw_size = ((uint32_t)hdr[0] << 24) | ((uint32_t)hdr[1] << 16) |
                      ((uint32_t)hdr[2] << 8) | (uint32_t)hdr[3];
  info.fourcc = ((uint32_t)hdr[4] << 24) | ((uint32_t)hdr[5] << 16) |
                ((uint32_t)hdr[6] << 8) | (uint32_t)hdr[7];

  if (raw_size == 1) {
    unsigned char ext[8];
    if (pread(fd, ext, sizeof(ext), offset + 8) != (ssize_t)sizeof(ext)) {
      return info;
    }
    uint64_t ext_size = read_be64(ext);
    if (ext_size < 16 || ext_size > (uint64_t)INT64_MAX) {
      return info;
    }
    info.size = (int64_t)ext_size;
    info.header_size = 16;
  } else if (raw_size == 0) {
    info.size = 0;
    info.header_size = 8;
  } else if (raw_size < 8) {
    info.size = -1;
  } else {
    info.size = (int64_t)raw_size;
    info.header_size = 8;
  }

  return info;
}

static off_t parse_chunks(int fd, off_t start, off_t end) {
  while (start >= 0 && start <= end - 8) {
    chunkinfo info = get_chunk(fd, start);
    if (info.size < 0) {
      return -1;
    }

    int64_t box_size = (info.size == 0) ? (int64_t)(end - start) : info.size;
    if (box_size < info.header_size || box_size > (int64_t)(end - start)) {
      return 0;
    }

    switch (info.fourcc) {
      case FOURCC("ctts"):
        return start;

      case FOURCC("moov"):
      case FOURCC("trak"):
      case FOURCC("mdia"):
      case FOURCC("minf"):
      case FOURCC("stbl"): {
        off_t off = parse_chunks(fd, start + info.header_size, start + (off_t)box_size);
        if (off < 0) {
          return -1;
        }
        if (off > 0) {
          return off;
        }
        break;
      }
    }

    start += (off_t)box_size;
  }
  return 0;
}

static off_t find_ctts(int fd) {
  struct stat st;
  if (fstat(fd, &st) < 0 || st.st_size < 8) {
    return 0;
  }

  chunkinfo info = get_chunk(fd, 0);
  if (info.size < info.header_size || info.fourcc != FOURCC("ftyp")) {
    return 0;
  }
  if (info.size > st.st_size) {
    return 0;
  }

  return parse_chunks(fd, (off_t)info.size, st.st_size);
}

static void mask_ctts_in_buffer(char *buffer, ssize_t numread, off_t offset, off_t cttsoffset) {
  if (cttsoffset <= 0 || numread <= 0) {
    return;
  }
  off_t fourcc_start = cttsoffset + 4;
  off_t fourcc_end = fourcc_start + 4;
  off_t buf_end = offset + (off_t)numread;
  off_t s = (offset > fourcc_start) ? offset : fourcc_start;
  off_t e = (buf_end < fourcc_end) ? buf_end : fourcc_end;
  if (e > s) {
    memset(buffer + (size_t)(s - offset), '@', (size_t)(e - s));
  }
}

#ifndef CTTS_PARSER_ONLY

const char *source;

static void convert_timestamp(struct timespec* ts, struct statx_timestamp* xts) {
  if (sizeof(ts->tv_sec) == 4 && xts->tv_sec > INT32_MAX) {
    ts->tv_sec = INT32_MAX;
  } else {
    ts->tv_sec = xts->tv_sec;
  }
  ts->tv_nsec = xts->tv_nsec;
}

static int statx2stat(struct stat* st, struct statx* stx) {
  memset(st, 0, sizeof(*st));

  if (stx->stx_mask & STATX_TYPE) {
    st->st_mode = stx->stx_mode & S_IFMT;
  }

  if (stx->stx_mask & STATX_MODE) {
    st->st_mode |= stx->stx_mode & ~S_IFMT;
  }

  if (stx->stx_mask & STATX_NLINK) {
    st->st_nlink = stx->stx_nlink;
  }

  if (stx->stx_mask & STATX_UID) {
    st->st_uid = stx->stx_uid;
  }

  if (stx->stx_mask & STATX_GID) {
    st->st_gid = stx->stx_gid;
  }

  if (stx->stx_mask & STATX_INO) {
    st->st_ino = stx->stx_ino;
  }

  if (stx->stx_mask & STATX_SIZE) {
    st->st_size = stx->stx_size;
  }

  if (stx->stx_mask & STATX_BLOCKS) {
    st->st_blocks = stx->stx_blocks;
  }

  if (stx->stx_mask & STATX_ATIME) {
    convert_timestamp(&st->st_atim, &stx->stx_atime);
  }

  if (stx->stx_mask & STATX_MTIME) {
    convert_timestamp(&st->st_mtim, &stx->stx_mtime);
  }

  if (stx->stx_mask & STATX_CTIME) {
    convert_timestamp(&st->st_ctim, &stx->stx_ctime);
  }

  st->st_rdev = makedev(stx->stx_rdev_major, stx->stx_rdev_minor);
  st->st_dev = makedev(stx->stx_dev_major, stx->stx_dev_minor);

  return 0;
}

static int mystat(const char* path, struct stat *st) {
  int ret = 0;
  struct statx stx;
  ret = statx(0, path, 0, STATX_BASIC_STATS, &stx);

  if (ret == 0) {
    return statx2stat(st, &stx);
  }
  printf("do_getattr: statx(%s) returned %d (%d: %s)\n", path, ret, errno, strerror(errno));

  ret = lstat(path, st);
  if (ret == 0) {
    return 0;
  }
  printf("do_getattr: lstat(%s) returned %d (%d: %s)\n", path, ret, errno, strerror(errno));
  return -errno;
}

static int do_getattr(const char *path, struct stat *st) {
  printf("do_getattr(%s)\n", path);
  char pathbuf[PATH_MAX];
  snprintf(pathbuf, sizeof(pathbuf), "%s%s", source, path);
  return mystat(pathbuf, st);
}

static int do_readdir(const char *path, void *buffer, fuse_fill_dir_t filler,
                      off_t offset, struct fuse_file_info *fi) {
  (void)offset;
  (void)fi;
  printf("do_readdir(%s)\n", path);

  char pathbuf[PATH_MAX];
  snprintf(pathbuf, sizeof(pathbuf), "%s%s", source, path);
  DIR *dir = opendir(pathbuf);
  if (!dir) {
    return -errno;
  }

  while (true) {
    struct dirent *ent = readdir(dir);
    if (!ent) {
      break;
    }
    filler(buffer, ent->d_name, NULL, 0);
  }
  closedir(dir);
  return 0;
}

typedef struct {
  int fd;
  off_t cttsoffset;
} filehandle;

static int do_open(const char *path, struct fuse_file_info *fi) {
  printf("do_open(%s)\n", path);

  if ((fi->flags & O_ACCMODE) != O_RDONLY) {
    printf("write not allowed\n");
    return -EACCES;
  }
  char pathbuf[PATH_MAX];
  snprintf(pathbuf, sizeof(pathbuf), "%s%s", source, path);

  int fd = open(pathbuf, O_RDONLY);
  if (fd < 0) {
    printf("couldn't open %s\n", pathbuf);
    return -errno;
  }
  off_t cttsoffset = find_ctts(fd);
  printf("cttsoffset: %lld\n", (long long)cttsoffset);
  filehandle *fh = new (std::nothrow) filehandle;
  if (!fh) {
    close(fd);
    return -ENOMEM;
  }
  fh->fd = fd;
  fh->cttsoffset = cttsoffset;
  fi->fh = (uint64_t)fh;
  return 0;
}

int do_release(const char *, struct fuse_file_info *fi) {
  filehandle *fh = (filehandle*)fi->fh;
  int fd = fh->fd;
  printf("do_release(%d)\n", fd);
  close(fd);
  delete fh;
  return 0;
}

static int do_read(const char *path, char *buffer, size_t size, off_t offset, struct fuse_file_info *fi) {
  printf("do_read(%s, %lld, %zu)\n", path, (long long)offset, size);

  filehandle *fh = (filehandle*)fi->fh;
  int fd = fh->fd;

  ssize_t numread = pread(fd, buffer, size, offset);
  if (numread < 0) {
    printf("couldn't read\n");
    return -errno;
  }

  mask_ctts_in_buffer(buffer, numread, offset, fh->cttsoffset);
  return (int)numread;
}

static struct fuse_operations ops = {
    .getattr = do_getattr,
    .open    = do_open,
    .read    = do_read,
    .release = do_release,
    .readdir = do_readdir,
};

int main(int argc, char *argv[]) {
  if (argc < 3) {
    return 1;
  }
  source = argv[1];
  struct stat statbuf;
  if (stat(source, &statbuf) < 0) {
    printf("%s does not exist\n", source);
    return 1;
  }
  argc--;
  for (int i = 1; i < argc; i++) {
    argv[i] = argv[i + 1];
  }

  return fuse_main(argc, argv, &ops, NULL);
}

#endif // CTTS_PARSER_ONLY
