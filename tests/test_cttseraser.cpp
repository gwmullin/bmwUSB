#define CTTS_PARSER_ONLY
#include "../teslausb-www/cttseraser.cpp"

#include <assert.h>
#include <vector>

static void write_be32(std::vector<unsigned char> &buf, size_t pos, uint32_t val) {
  buf[pos] = (unsigned char)((val >> 24) & 0xff);
  buf[pos + 1] = (unsigned char)((val >> 16) & 0xff);
  buf[pos + 2] = (unsigned char)((val >> 8) & 0xff);
  buf[pos + 3] = (unsigned char)(val & 0xff);
}

static void write_be64(int fd, off_t pos, uint64_t val) {
  unsigned char b[8];
  for (int i = 0; i < 8; i++) {
    b[7 - i] = (unsigned char)(val & 0xff);
    val >>= 8;
  }
  assert(pwrite(fd, b, 8, pos) == 8);
}

static void append_box(std::vector<unsigned char> &buf, const char *fourcc, const std::vector<unsigned char> &payload) {
  size_t off = buf.size();
  buf.resize(off + 8 + payload.size());
  write_be32(buf, off, (uint32_t)(8 + payload.size()));
  memcpy(&buf[off + 4], fourcc, 4);
  if (!payload.empty()) {
    memcpy(&buf[off + 8], payload.data(), payload.size());
  }
}

static int make_temp_fd() {
  char tmpl[] = "/tmp/ctts_test_XXXXXX";
  int fd = mkstemp(tmpl);
  assert(fd >= 0);
  unlink(tmpl);
  return fd;
}

static void test_standard_ctts_erasure() {
  std::vector<unsigned char> ctts_payload(8, 0);
  std::vector<unsigned char> stbl_payload;
  append_box(stbl_payload, "ctts", ctts_payload);
  std::vector<unsigned char> minf_payload;
  append_box(minf_payload, "stbl", stbl_payload);
  std::vector<unsigned char> mdia_payload;
  append_box(mdia_payload, "minf", minf_payload);
  std::vector<unsigned char> trak_payload;
  append_box(trak_payload, "mdia", mdia_payload);
  std::vector<unsigned char> moov_payload;
  append_box(moov_payload, "trak", trak_payload);

  std::vector<unsigned char> file;
  append_box(file, "ftyp", {'i', 's', 'o', 'm', 0, 0, 0, 0});
  off_t expected_ctts = (off_t)(file.size() + 8 + 8 + 8 + 8 + 8);
  append_box(file, "moov", moov_payload);

  int fd = make_temp_fd();
  assert(write(fd, file.data(), file.size()) == (ssize_t)file.size());

  off_t found = find_ctts(fd);
  assert(found == expected_ctts);

  char readbuf[256];
  ssize_t nr = pread(fd, readbuf, sizeof(readbuf), 0);
  assert(nr == (ssize_t)file.size());
  mask_ctts_in_buffer(readbuf, nr, 0, found);
  assert(memcmp(readbuf + found + 4, "@@@@", 4) == 0);
  close(fd);
}

static void test_open_mdat_size_zero_does_not_loop() {
  std::vector<unsigned char> file;
  append_box(file, "ftyp", {'i', 's', 'o', 'm', 0, 0, 0, 0});
  size_t mdat_off = file.size();
  file.resize(mdat_off + 16, 0xaa);
  write_be32(file, mdat_off, 0); // size == 0 means extends to EOF
  memcpy(&file[mdat_off + 4], "mdat", 4);

  int fd = make_temp_fd();
  assert(write(fd, file.data(), file.size()) == (ssize_t)file.size());

  off_t found = find_ctts(fd);
  assert(found == 0);
  close(fd);
}

static void test_large_64bit_box_beyond_95mb() {
  int fd = make_temp_fd();
  std::vector<unsigned char> ftyp;
  append_box(ftyp, "ftyp", {'i', 's', 'o', 'm', 0, 0, 0, 0});
  assert(pwrite(fd, ftyp.data(), ftyp.size(), 0) == (ssize_t)ftyp.size());

  // Sparse 110 MB mdat box using 64-bit largesize (raw_size == 1)
  off_t mdat_off = (off_t)ftyp.size();
  uint64_t mdat_size = 110ULL * 1024ULL * 1024ULL;
  unsigned char mdat_hdr[8] = {0, 0, 0, 1, 'm', 'd', 'a', 't'};
  assert(pwrite(fd, mdat_hdr, 8, mdat_off) == 8);
  write_be64(fd, mdat_off + 8, mdat_size);

  off_t moov_off = mdat_off + (off_t)mdat_size;
  std::vector<unsigned char> ctts_payload(8, 0);
  std::vector<unsigned char> stbl_payload;
  append_box(stbl_payload, "ctts", ctts_payload);
  std::vector<unsigned char> moov_payload;
  append_box(moov_payload, "stbl", stbl_payload);
  std::vector<unsigned char> moov_box;
  append_box(moov_box, "moov", moov_payload);

  assert(pwrite(fd, moov_box.data(), moov_box.size(), moov_off) == (ssize_t)moov_box.size());

  off_t expected_ctts = moov_off + 8 + 8;
  off_t found = find_ctts(fd);
  assert(found == expected_ctts);
  close(fd);
}

int main() {
  test_standard_ctts_erasure();
  test_open_mdat_size_zero_does_not_loop();
  test_large_64bit_box_beyond_95mb();
  printf("All cttseraser parser tests passed!\n");
  return 0;
}
