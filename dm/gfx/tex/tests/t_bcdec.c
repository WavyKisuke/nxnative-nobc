// Regression tests for the CPU BC decoder on devices without native BC texture support.
#include "../nvn_bcdec.h"
#include <stdio.h>
#include <string.h>

static int checks, failures;
#define CHECK(c, ...) do { \
    checks++; \
    if (!(c)) { failures++; printf("FAIL: "); printf(__VA_ARGS__); printf("\n"); } \
} while (0)

static void test_format_map(void) {
    uint32_t pf = 0; int bpp = 0;
    CHECK(nvn_bc_unpacked(0x49, &pf, &bpp) && pf == 10 && bpp == 1, "BC4 must unpack to R8");
    CHECK(nvn_bc_unpacked(0x4b, &pf, &bpp) && pf == 30 && bpp == 2, "BC5 must unpack to RG8");
    CHECK(nvn_bc_unpacked(0x4f, &pf, &bpp) && pf == 115 && bpp == 8, "BC6H must unpack to RGBA16F");
    CHECK(nvn_bc_unpacked(0x4d, &pf, &bpp) && pf == 70 && bpp == 4, "BC7 must unpack to RGBA8");
    CHECK(nvn_bc_unpacked(0x4e, &pf, &bpp) && pf == 71 && bpp == 4, "BC7 sRGB must unpack to RGBA8 sRGB");
    CHECK(!nvn_bc_unpacked(0x25, &pf, &bpp), "an uncompressed format must not be treated as BC");
}

static void test_bc4_rows_and_padding(void) {
    const uint8_t block[8] = {255, 0, 0, 0, 0, 0, 0, 0}; // all indices select endpoint 0
    uint8_t pixels[10]; memset(pixels, 0xA5, sizeof pixels);
    CHECK(nvn_bc_decode(0x49, block, sizeof block, 3, 2, pixels, 5) == 0, "BC4 odd-size decode must succeed");
    for (int y = 0; y < 2; y++) {
        for (int x = 0; x < 3; x++) CHECK(pixels[y * 5 + x] == 255, "BC4 pixel (%d,%d) should be endpoint 0", x, y);
        CHECK(pixels[y * 5 + 3] == 0xA5 && pixels[y * 5 + 4] == 0xA5, "BC4 row padding must remain untouched");
    }
}

static void test_bc5_channels(void) {
    const uint8_t block[16] = {
        255, 0, 0, 0, 0, 0, 0, 0, // R endpoint 0
        128, 0, 0, 0, 0, 0, 0, 0  // G endpoint 0
    };
    uint8_t pixels[4 * 4 * 2]; memset(pixels, 0, sizeof pixels);
    CHECK(nvn_bc_decode(0x4b, block, sizeof block, 4, 4, pixels, 8) == 0, "BC5 decode must succeed");
    for (int i = 0; i < 16; i++) {
        CHECK(pixels[i * 2] == 255, "BC5 red channel %d should be 255", i);
        CHECK(pixels[i * 2 + 1] == 128, "BC5 green channel %d should be 128", i);
    }
}

static void test_bc7_is_not_forced_magenta(uint32_t format) {
    // BC7 mode 6: unary mode bit 6 set; zero endpoints and indices form a valid uniform block.
    const uint8_t block[16] = {0x40};
    uint8_t pixels[4 * 4 * 4]; memset(pixels, 0xA5, sizeof pixels);
    CHECK(nvn_bc_decode(format, block, sizeof block, 4, 4, pixels, 16) == 0, "BC7 format %#x decode must succeed", format);
    int all_magenta = 1;
    for (int i = 0; i < 16; i++) {
        const uint8_t *p = pixels + i * 4;
        if (p[0] != 255 || p[1] != 0 || p[2] != 255 || p[3] != 255) all_magenta = 0;
    }
    CHECK(!all_magenta, "BC7 format %#x must return decoded texels, not the magenta diagnostic fill", format);
}

int main(void) {
    test_format_map();
    test_bc4_rows_and_padding();
    test_bc5_channels();
    test_bc7_is_not_forced_magenta(0x4d);
    test_bc7_is_not_forced_magenta(0x4e);
    printf("BC decoder: %d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
