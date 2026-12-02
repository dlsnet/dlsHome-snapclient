#!/usr/bin/env python3
"""Compile the production HTTPS handlers against deterministic HTTP boundaries."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
server = (root / "components/ui_http_server/ui_http_server.c").read_text()
auth = (root / "components/ui_http_server/management_auth.c").read_text()


def function(source, signature):
    start = source.index(signature)
    opening = source.index("{", start)
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


auth_gate = "\n".join(function(auth, signature) for signature in (
    "static bool header(", "bool management_auth_origin(",
    "bool management_auth_bootstrap_check("))
handlers = "\n".join(function(server, f"static esp_err_t {name}(") for name in
                     ("root_get_handler", "login_post_handler", "logout_post_handler"))

check = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define HTTPD_400_BAD_REQUEST 400
#define HTTPD_401_UNAUTHORIZED 401
#define HTTPD_403_FORBIDDEN 403
#define HTTPD_408_REQ_TIMEOUT 408
typedef int esp_err_t;
typedef struct {
    const char *incoming, *host, *origin, *csrf_header;
    int content_len, read_pos, fail_after, recv_calls;
} httpd_req_t;
static const unsigned char index_html_start[] = "<html>before __CSRF__ after</html>";
#define index_html_end (index_html_start + sizeof(index_html_start) - 1)
static const char bootstrap[65] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
static const char cookie_value[65] = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
static const char csrf_value[65] = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc";
static const char password[] = "correctpassword";
static bool session_allowed;
static int login_result, login_calls, logout_calls, zeroizes;
static char status[40], cookie[160], cache[32], retry[16], type[80], body[3000];
static size_t body_len;
static void reset(void) {
    memset(status,0,sizeof(status)); memset(cookie,0,sizeof(cookie));
    memset(cache,0,sizeof(cache)); memset(retry,0,sizeof(retry));
    memset(type,0,sizeof(type)); memset(body,0,sizeof(body)); body_len=0;
    login_calls=logout_calls=zeroizes=0;
}
static void add_body(const char *s, size_t n) {
    assert(body_len+n < sizeof(body));
    if (n) memcpy(body+body_len,s,n);
    body_len += n; body[body_len]=0;
}
static bool management_auth_check(httpd_req_t *req) { (void)req; return session_allowed; }
static const char *management_auth_bootstrap(void) { return bootstrap; }
static bool equal_secret(const void *a, const void *b, size_t n) {
    const uint8_t *left=a, *right=b; uint8_t different=0;
    for (size_t i=0;i<n;i++) different |= left[i]^right[i];
    return different==0;
}
static const char *request_header(httpd_req_t *req, const char *name) {
    if (!strcmp(name,"Host")) return req->host;
    if (!strcmp(name,"Origin")) return req->origin;
    if (!strcmp(name,"X-CSRF-Token")) return req->csrf_header;
    return NULL;
}
static size_t httpd_req_get_hdr_value_len(httpd_req_t *req, const char *name) {
    const char *value=request_header(req,name); return value ? strlen(value) : 0;
}
static int httpd_req_get_hdr_value_str(httpd_req_t *req, const char *name, char *out, size_t size) {
    const char *value=request_header(req,name);
    if (!value || strlen(value)>=size) return ESP_FAIL;
    strcpy(out,value); return ESP_OK;
}
static int management_auth_login(const uint8_t *bytes, size_t n, char out_cookie[65], char out_csrf[65]) {
    assert(n == strlen(password) && memcmp(bytes,password,n)==0);
    login_calls++;
    if (!login_result) { memcpy(out_cookie,cookie_value,65); memcpy(out_csrf,csrf_value,65); }
    return login_result;
}
static void management_auth_logout(void) { logout_calls++; }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p,0,n); zeroizes++; }
static int httpd_req_recv(httpd_req_t *req, char *out, size_t max) {
    req->recv_calls++;
    if (req->fail_after >= 0 && req->read_pos >= req->fail_after) return -1;
    size_t remaining = req->content_len - req->read_pos;
    size_t take = remaining < max ? remaining : max;
    if (take > 7) take = 7;
    memcpy(out,req->incoming+req->read_pos,take);
    req->read_pos += take;
    return (int)take;
}
static int httpd_resp_send_err(httpd_req_t *req, int code, const char *text) {
    (void)req; snprintf(status,sizeof(status),"%d",code);
    add_body(text,strlen(text)); return ESP_OK;
}
static int httpd_resp_set_status(httpd_req_t *req, const char *value) {
    (void)req; snprintf(status,sizeof(status),"%s",value); return ESP_OK;
}
static int httpd_resp_set_hdr(httpd_req_t *req,const char *name,const char *value) {
    (void)req;
    char *out = !strcmp(name,"Set-Cookie") ? cookie :
                !strcmp(name,"Cache-Control") ? cache : retry;
    size_t cap = out==cookie ? sizeof(cookie) : out==cache ? sizeof(cache) : sizeof(retry);
    snprintf(out,cap,"%s",value); return ESP_OK;
}
static int httpd_resp_set_type(httpd_req_t *req,const char *value) {
    (void)req; snprintf(type,sizeof(type),"%s",value); return ESP_OK;
}
static int httpd_resp_sendstr(httpd_req_t *req,const char *text) {
    (void)req; add_body(text,strlen(text)); return ESP_OK;
}
static int httpd_resp_send(httpd_req_t *req,const char *data,size_t len) {
    (void)req; if (data) add_body(data,len); return ESP_OK;
}
static int httpd_resp_send_chunk(httpd_req_t *req,const char *data,size_t len) {
    return httpd_resp_send(req,data,len);
}
''' + auth_gate + "\n" + handlers + r'''
int main(void) {
    httpd_req_t req = {.incoming=password,.content_len=(int)strlen(password),.fail_after=-1,
                       .host="device.local:443",.origin="https://device.local:443",
                       .csrf_header=bootstrap};
    reset();
    assert(root_get_handler(&req)==ESP_OK);
    assert(strstr(body,bootstrap) && !strstr(body,"__CSRF__"));
    assert(!strcmp(cache,"no-store") && strstr(type,"text/html"));

    reset(); req.origin=NULL;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"403"));
    assert(req.recv_calls==0 && login_calls==0 && !cookie[0]);
    reset(); req.origin="https://foreign.local";
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"403") && req.recv_calls==0);
    reset(); req.origin="https://device.local:443"; req.csrf_header=NULL;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"403") && req.recv_calls==0);
    reset(); req.csrf_header="wrong";
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"403") && req.recv_calls==0);

    reset(); req.csrf_header=bootstrap; req.content_len=11;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"400"));
    assert(req.recv_calls==0 && login_calls==0);
    reset(); req.content_len=65;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"400"));
    assert(req.recv_calls==0 && login_calls==0);

    reset(); req.content_len=(int)strlen(password); req.read_pos=0; req.fail_after=7;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"408"));
    assert(req.recv_calls==2 && login_calls==0 && zeroizes==1 && !cookie[0]);

    reset(); req.read_pos=0; req.fail_after=-1; login_result=1;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"401"));
    assert(login_calls==1 && zeroizes==1 && !cookie[0] && !strstr(body,password));

    reset(); req.read_pos=0; login_result=2;
    assert(login_post_handler(&req)==ESP_OK && !strcmp(status,"429 Too Many Requests"));
    assert(!strcmp(retry,"60") && !cookie[0] && !strstr(body,password));

    reset(); req.read_pos=0; login_result=0;
    assert(login_post_handler(&req)==ESP_OK && login_calls==1 && zeroizes==1);
    assert(strstr(cookie,cookie_value) && strstr(cookie,"Secure; HttpOnly; SameSite=Strict"));
    assert(!strcmp(cache,"no-store") && !strcmp(type,"application/json"));
    assert(strstr(body,csrf_value) && !strstr(body,password));

    reset(); req.content_len=1;
    assert(logout_post_handler(&req)==ESP_OK && !strcmp(status,"400") && logout_calls==0);
    reset(); req.content_len=0; session_allowed=false;
    assert(logout_post_handler(&req)==ESP_OK && !strcmp(status,"403") && logout_calls==0);
    reset(); session_allowed=true;
    assert(logout_post_handler(&req)==ESP_OK && logout_calls==1);
    assert(strstr(cookie,"Max-Age=0") && strstr(cookie,"Secure; HttpOnly; SameSite=Strict"));
    assert(!body_len && !strcmp(cache,"no-store"));
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="management-http-") as temp:
    path, binary = Path(temp) / "check.c", Path(temp) / "check"
    path.write_text(check)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Production HTTPS handlers: Origin, CSRF, body cap, timeout, auth errors, security headers, logout and page pass")
