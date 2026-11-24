#ifndef PATRM_APP_OLED_H
#define PATRM_APP_OLED_H

#include <stdint.h>

void oled_init(void);
void oled_status(const char *line1, const char *line2, const char *line3);
void oled_job_status(uint32_t mode, uint32_t width, uint32_t height,
                     const char *state, uint32_t cycles);

#endif
