#pragma once

#include <stdbool.h>
#include "esp_err.h"
#include "esp_http_server.h"

esp_err_t management_update_start(void);
esp_err_t management_update_status(httpd_req_t *req);
bool management_update_active(void);
esp_err_t management_update_confirm(httpd_req_t *req);
esp_err_t management_update_upload(httpd_req_t *req);
esp_err_t management_update_feed_get(httpd_req_t *req);
esp_err_t management_update_feed_put(httpd_req_t *req);
esp_err_t management_update_feed_check(httpd_req_t *req);
esp_err_t management_update_feed_install(httpd_req_t *req);
esp_err_t management_update_feed_cancel(httpd_req_t *req);
bool management_update_busy(void);
