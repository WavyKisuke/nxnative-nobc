"""Regression test for the production software-BC GPU-producer gate.

Usage: CC=clang python -m unittest dm.gfx.tests.test_bc_source_sync
This tests CPU ordering with deterministic queued producers; it does not execute Metal.
"""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

source = Path(__file__).resolve().parents[1] / "nvn" / "nvn_mtl.m"
text = source.read_text(encoding="utf-8")
start = text.index("static int bc_source_ready(")
end = text.index("\n}", start) + 2
gate = text[start:end]

harness = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <assert.h>
#define WS_DIAG 0
#define RED_ONCE(...) ((void)0)
#define MLOG(...) ((void)0)
static unsigned flags, waits, timeout;
static int g_sbw_over;
static uint8_t source_bytes[8], pixels[4];
static int overlaps(uint64_t lo, uint64_t hi) {
    uint64_t a=(uint64_t)(uintptr_t)source_bytes, b=a+sizeof source_bytes;
    return lo<b && a<hi;
}
static int pend_hits(uint64_t a, uint64_t n) { return (flags&1) && overlaps(a,a+n); }
static int sbw_hits(uint64_t a, uint64_t b) { return (flags&2) && overlaps(a,b); }
static int gw_live(uint64_t a, uint64_t b) { return (flags&4) && overlaps(a,b); }
static int gpu_read_wait(int site) {
    (void)site; waits++;
    if (timeout) return 0;
    memset(source_bytes, 0x2a, sizeof source_bytes); /* GPU's new texture blocks */
    return 1;
}
'''
harness += gate
harness += r'''
/* Deterministic stand-in for the decoder: output reflects the source block. */
static int decode(void) {
    if (!bc_source_ready((uint64_t)(uintptr_t)source_bytes, sizeof source_bytes)) return 0;
    memset(pixels, source_bytes[0], sizeof pixels);
    return 1;
}
int main(void) {
    memset(source_bytes, 0x11, sizeof source_bytes); /* stale CPU-visible data */
    flags=1; waits=0;
    assert(decode() && waits==1);
    for (unsigned i=0;i<sizeof pixels;i++) assert(pixels[i]==0x2a);

    flags=0; waits=0; memset(source_bytes,0x33,sizeof source_bytes);
    assert(decode() && waits==0);
    for (unsigned i=0;i<sizeof pixels;i++) assert(pixels[i]==0x33);

    for (unsigned f=1;f<=4;f<<=1) {
        flags=f==4 ? 0 : f; g_sbw_over=f==4; waits=0;
        memset(source_bytes,0x11,sizeof source_bytes);
        assert(decode() && waits==1);
        for (unsigned i=0;i<sizeof pixels;i++) assert(pixels[i]==0x2a);
    }

    flags=7; g_sbw_over=0; waits=0;
    assert(bc_source_ready((uint64_t)(uintptr_t)(source_bytes+8),8) && waits==0);

    timeout=1; waits=0; memset(source_bytes,0x11,sizeof source_bytes);
    memset(pixels,0xa5,sizeof pixels);
    assert(!decode() && waits==1);
    for (unsigned i=0;i<sizeof pixels;i++) assert(pixels[i]==0xa5);
    puts("PASS: CPU-only, queued copy, shader write, prior submission, overflow, non-overlap, timeout");
    return 0;
}
'''

class BCSourceSyncTests(unittest.TestCase):
    def test_cpu_and_queued_gpu_producer_ordering(self):
        compiler = shutil.which(os.environ.get("CC", "cc"))
        if not compiler:
            self.skipTest("a C compiler is required (set CC)")
        with tempfile.TemporaryDirectory(prefix="bc-source-sync-") as tmp:
            c_file = Path(tmp) / "test.c"
            executable = Path(tmp) / "test"
            c_file.write_text(harness, encoding="utf-8")
            subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", str(c_file), "-o", str(executable)], check=True)
            subprocess.run([str(executable)], check=True)


if __name__ == "__main__":
    unittest.main()
