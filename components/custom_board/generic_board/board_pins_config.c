/*
 * ESPRESSIF MIT License
 *
 * Copyright (c) 2020 <ESPRESSIF SYSTEMS (SHANGHAI) CO., LTD>
 *
 * Permission is hereby granted for use on all ESPRESSIF SYSTEMS products, in
 * which case, it is free of charge, to any person obtaining a copy of this
 * software and associated documentation files (the "Software"), to deal in the
 * Software without restriction, including without limitation the rights to use,
 * copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
 * the Software, and to permit persons to whom the Software is furnished to do
 * so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in
 * all copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 *
 */

#include <string.h>

#include "audio_error.h"
#include "audio_mem.h"
#include "board.h"
#include "dlshome_board.h"
#include "driver/gpio.h"
#include "esp_log.h"

#if SOC_I2S_NUM > 1
#define I2S_NUM_MAX I2S_NUM_1 + 1
#endif

static const char *TAG = "GENERIC_BOARD";

esp_err_t get_i2c_pins(i2c_port_t port, i2c_config_t *i2c_config) {
  AUDIO_NULL_CHECK(TAG, i2c_config, return ESP_FAIL);
  if (port == I2C_NUM_0 || port == I2C_NUM_1) {
    i2c_config->sda_io_num = DLSHOME_I2C_SDA_GPIO;
    i2c_config->scl_io_num = DLSHOME_I2C_SCL_GPIO;
  } else {
    i2c_config->sda_io_num = -1;
    i2c_config->scl_io_num = -1;
    ESP_LOGE(TAG, "i2c port %d is not supported", port);
    return ESP_FAIL;
  }

  ESP_LOGI(TAG, "I2C pins: sda=%d, scl=%d", 
    i2c_config->sda_io_num, i2c_config->scl_io_num
  );
  return ESP_OK;
}

esp_err_t get_i2s_pins(int port, board_i2s_pin_t *i2s_config) {
  AUDIO_NULL_CHECK(TAG, i2s_config, return ESP_FAIL);
  if (port == I2S_NUM_0) {
    i2s_config->mck_io_num = DLSHOME_I2S_MCLK_GPIO;
    i2s_config->bck_io_num = DLSHOME_I2S_BCLK_GPIO;
    i2s_config->ws_io_num = DLSHOME_I2S_LRCLK_GPIO;
    i2s_config->data_out_num = DLSHOME_I2S_DOUT_GPIO;
    i2s_config->data_in_num = -1;
  } else {
    memset(i2s_config, -1, sizeof(board_i2s_pin_t));
    ESP_LOGE(TAG, "i2s port %d is not supported", port);
    return ESP_FAIL;
  }

  ESP_LOGI(TAG, "I2S pins: mck=%d, bck=%d, ws=%d, dout=%d, din=%d", 
    i2s_config->mck_io_num, i2s_config->bck_io_num, i2s_config->ws_io_num, i2s_config->data_out_num, i2s_config->data_in_num 
  );

  return ESP_OK;
}
