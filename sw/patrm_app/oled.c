/* Optional Rev D demo display. The ARM sends SSD1306 commands over six AXI GPIO outputs.
 * Power sequence and panel orientation follow the Digilent Zedboard-OLED reference.
 */
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

#include "oled.h"
#include "patrm_regs.h"
#include "sleep.h"
#include "xil_io.h"

#define OLED_GPIO_DATA 0x41200000U  /* Vivado GP0 address in build.tcl */
#define OLED_WIDTH     128U
#define OLED_PAGES     4U
#define GLYPH_WIDTH    5U
#define CHAR_WIDTH     (GLYPH_WIDTH + 1U)
#define TEXT_COLUMNS   (OLED_WIDTH / CHAR_WIDTH)

enum {
    OLED_DC = 1U << 0,
    OLED_RESET_N = 1U << 1,
    OLED_CLOCK = 1U << 2,
    OLED_DATA = 1U << 3,
    OLED_VBAT_OFF = 1U << 4,
    OLED_VDD_OFF = 1U << 5
};

/* Reset released, serial clock idle low, both active-low supplies disabled. */
static uint32_t pins = OLED_RESET_N | OLED_VBAT_OFF | OLED_VDD_OFF;

/* Five columns per character, least significant bit at the top. Only status text is needed. */
static const uint8_t glyphs[128][GLYPH_WIDTH] = {
    ['0'] = {0x3E,0x51,0x49,0x45,0x3E}, ['1'] = {0x00,0x42,0x7F,0x40,0x00},
    ['2'] = {0x42,0x61,0x51,0x49,0x46}, ['3'] = {0x21,0x41,0x45,0x4B,0x31},
    ['4'] = {0x18,0x14,0x12,0x7F,0x10}, ['5'] = {0x27,0x45,0x45,0x45,0x39},
    ['6'] = {0x3C,0x4A,0x49,0x49,0x30}, ['7'] = {0x01,0x71,0x09,0x05,0x03},
    ['8'] = {0x36,0x49,0x49,0x49,0x36}, ['9'] = {0x06,0x49,0x49,0x29,0x1E},
    ['A'] = {0x7E,0x11,0x11,0x11,0x7E}, ['B'] = {0x7F,0x49,0x49,0x49,0x36},
    ['C'] = {0x3E,0x41,0x41,0x41,0x22}, ['D'] = {0x7F,0x41,0x41,0x22,0x1C},
    ['E'] = {0x7F,0x49,0x49,0x49,0x41}, ['F'] = {0x7F,0x09,0x09,0x09,0x01},
    ['G'] = {0x3E,0x41,0x49,0x49,0x7A}, ['I'] = {0x00,0x41,0x7F,0x41,0x00},
    ['J'] = {0x20,0x40,0x41,0x3F,0x01}, ['L'] = {0x7F,0x40,0x40,0x40,0x40},
    ['M'] = {0x7F,0x02,0x0C,0x02,0x7F}, ['N'] = {0x7F,0x04,0x08,0x10,0x7F},
    ['O'] = {0x3E,0x41,0x41,0x41,0x3E}, ['P'] = {0x7F,0x09,0x09,0x09,0x06},
    ['R'] = {0x7F,0x09,0x19,0x29,0x46}, ['S'] = {0x46,0x49,0x49,0x49,0x31},
    ['T'] = {0x01,0x01,0x7F,0x01,0x01}, ['U'] = {0x3F,0x40,0x40,0x40,0x3F},
    ['X'] = {0x63,0x14,0x08,0x14,0x63}, ['Y'] = {0x07,0x08,0x70,0x08,0x07},
    [':'] = {0x00,0x36,0x36,0x00,0x00}
};

static void write_pins(uint32_t value)
{
    Xil_Out32(OLED_GPIO_DATA, value);
}

static void write_byte(uint8_t byte)
{
    for (uint32_t mask = 0x80U; mask != 0U; mask >>= 1) {
        uint32_t levels = pins | ((byte & mask) != 0U ? OLED_DATA : 0U);
        write_pins(levels);
        usleep(1U);
        write_pins(levels | OLED_CLOCK);
        usleep(1U);
    }
    write_pins(pins);
}

static void send_commands(const uint8_t *commands, size_t count)
{
    pins &= ~OLED_DC;
    write_pins(pins);
    for (size_t i = 0; i < count; ++i) {
        write_byte(commands[i]);
    }
}

void oled_status(const char *line1, const char *line2, const char *line3)
{
    const char *const lines[OLED_PAGES] = {line1, line2, line3, ""};
    const uint8_t window[] = {0x21, 0x00, OLED_WIDTH - 1U, 0x22, 0x00, OLED_PAGES - 1U};
    send_commands(window, sizeof(window));
    pins |= OLED_DC;
    write_pins(pins);

    for (unsigned int page = 0; page < OLED_PAGES; ++page) {
        const char *text = lines[page];
        for (unsigned int col = 0; col < TEXT_COLUMNS; ++col) {
            unsigned char ch = (unsigned char)*text;
            if (ch != 0U) {
                ++text;
            }
            if (ch >= sizeof(glyphs) / sizeof(glyphs[0])) {
                ch = ' ';
            }
            for (unsigned int i = 0; i < GLYPH_WIDTH; ++i) {
                write_byte(glyphs[ch][i]);
            }
            write_byte(0U);
        }
        for (unsigned int col = TEXT_COLUMNS * CHAR_WIDTH; col < OLED_WIDTH; ++col) {
            write_byte(0U);
        }
    }
}

void oled_job_status(uint32_t mode, uint32_t width, uint32_t height,
                     const char *state, uint32_t cycles)
{
    const char *mode_label = "MODE";
    if (mode == PATRM_MODE_GRAY) {
        mode_label = "GRAY";
    } else if (mode == PATRM_MODE_BAYER_A) {
        mode_label = "BAYER A";
    }

    char title[40];
    char counters[TEXT_COLUMNS + 1U] = "";
    (void)snprintf(title, sizeof(title), "%s %uX%u", mode_label,
                   (unsigned int)width, (unsigned int)height);
    if (cycles != 0U) {
        (void)snprintf(counters, sizeof(counters), "CYCLES: %u", (unsigned int)cycles);
    }
    oled_status(title, state, counters);
}

void oled_init(void)
{
    const uint8_t display_off[] = {0xAE};
    const uint8_t configure_power[] = {0x8D, 0x14, 0xD9, 0xF1};
    const uint8_t configure_panel[] = {
        0x81, 0x0F, 0xA0, 0xC0, 0xDA, 0x00, /* contrast, orientation, COM pin layout */
        0xA8, 0x1F, 0xD3, 0x00, 0x40,       /* 32 rows, zero offset, start at row 0 */
        0x20, 0x00, 0xA4, 0xA6              /* horizontal addressing, GDDRAM, normal pixels */
    };
    const uint8_t display_on[] = {0xAF};

    pins = OLED_RESET_N | OLED_VBAT_OFF | OLED_VDD_OFF;
    write_pins(pins);
    pins &= ~OLED_VDD_OFF;
    write_pins(pins);
    usleep(1000U);
    send_commands(display_off, sizeof(display_off));

    pins &= ~OLED_RESET_N;
    write_pins(pins);
    usleep(1000U);
    pins |= OLED_RESET_N;
    write_pins(pins);
    usleep(1000U);
    send_commands(configure_power, sizeof(configure_power));

    pins &= ~OLED_VBAT_OFF;
    write_pins(pins);
    usleep(100000U);
    send_commands(configure_panel, sizeof(configure_panel));
    oled_status("", "", "");
    send_commands(display_on, sizeof(display_on));
}
