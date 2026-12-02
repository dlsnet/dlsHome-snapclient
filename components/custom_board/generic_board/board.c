/*
 * ESPRESSIF MIT License
 *
 * Copyright (c) 2020 <ESPRESSIF SYSTEMS (SHANGHAI) CO., LTD>
 *
 * Permission is hereby granted for use on all ESPRESSIF SYSTEMS products, in
 * which case, it is free of charge, to any person obtaining a copy of this
 * software and associated documentation files (the "Software"), to deal in the
 * Software without restriction, including without limitation the rights to
 * use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in
 * all copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
 * FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
 * IN THE SOFTWARE.
 *
 */

#include "board.h"

#include "audio_mem.h"
#include "dlshome_board.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

extern audio_hal_func_t AUDIO_CODEC_PCM5102A_DEFAULT_HANDLE;
#define AUDIO_CODEC_DEFAULT_HANDLE AUDIO_CODEC_PCM5102A_DEFAULT_HANDLE

static const char *TAG = "AUDIO_BOARD";

static audio_board_handle_t board_handle = 0;

audio_board_handle_t audio_board_init(void) {
  if (board_handle) {
    ESP_LOGW(TAG, "The board has already been initialized!");
    return board_handle;
  }
  board_handle =
      (audio_board_handle_t)audio_calloc(1, sizeof(struct audio_board_handle));
  AUDIO_MEM_CHECK(TAG, board_handle, return NULL);
  board_handle->audio_hal = audio_board_codec_init();
  if (!board_handle->audio_hal) {
    free(board_handle);
    board_handle = NULL;
    return NULL;
  }
  ESP_LOGI(TAG, "board-handle done");
  return board_handle;
}

audio_hal_handle_t audio_board_codec_init(void) {
  ESP_LOGI("HAL", "INIT");
  audio_hal_codec_config_t audio_codec_cfg = AUDIO_CODEC_DEFAULT_CONFIG();

  audio_hal_handle_t codec_hal =
      audio_hal_init(&audio_codec_cfg, &AUDIO_CODEC_DEFAULT_HANDLE);
  ESP_LOGI("HAL", "codec_hal done");

  AUDIO_NULL_CHECK(TAG, codec_hal, return NULL);
  return codec_hal;
}

audio_board_handle_t audio_board_get_handle(void) { return board_handle; }

esp_err_t audio_board_deinit(audio_board_handle_t audio_board) {
  esp_err_t ret = ESP_OK;
  ret |= audio_hal_deinit(audio_board->audio_hal);
  free(audio_board);
  board_handle = NULL;
  return ret;
}

esp_err_t audio_board_power_init(void) {
  gpio_config_t outputs = {
    .pin_bit_mask = (1ULL << DLSHOME_AMP_ENABLE_GPIO) | (1ULL << DLSHOME_DAC_ENABLE_GPIO),
    .mode = GPIO_MODE_OUTPUT,
  };
  esp_err_t err = gpio_config(&outputs);
  if (err != ESP_OK) return err;
  return audio_board_set_power(false);
}

esp_err_t audio_board_set_power(bool enabled) {
  // Bring the DAC up before the amplifier. Turn off the amplifier first.
  gpio_num_t first = enabled ? DLSHOME_DAC_ENABLE_GPIO : DLSHOME_AMP_ENABLE_GPIO;
  gpio_num_t second = enabled ? DLSHOME_AMP_ENABLE_GPIO : DLSHOME_DAC_ENABLE_GPIO;
  esp_err_t err = gpio_set_level(first, enabled);
  if (enabled && err != ESP_OK) return err;
  vTaskDelay(pdMS_TO_TICKS(DLSHOME_AUDIO_POWER_STEP_MS));
  esp_err_t second_error = gpio_set_level(second, enabled);
  if (enabled && second_error != ESP_OK) gpio_set_level(first, 0);
  vTaskDelay(pdMS_TO_TICKS(DLSHOME_AUDIO_POWER_STEP_MS));
  return err != ESP_OK ? err : second_error;
}
