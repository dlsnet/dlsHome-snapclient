#!/usr/bin/env python3
"""Check clock packet ownership and bounded socket waits with production code."""

from pathlib import Path
import subprocess
import tempfile


root = Path(__file__).resolve().parents[1]
main = (root / "main/main.c").read_text()
start = main.index("static err_t send_packet(")
end = main.index("\n/**", main.index("static int receive_timeout_ms(", start))
functions = main[start:end]

source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define BASE_MESSAGE_SIZE 26
#define TIME_MESSAGE_SIZE 8
#define SNAPCAST_MESSAGE_TIME 4
#define TELEMETRY_SYNC_WRITE_FAILED 1
#define NETCONN_COPY 1
#define ERR_OK 0
#define ERR_VAL -1
#define ERR_TIMEOUT -2

typedef int err_t;
typedef struct { int32_t sec, usec; } tv_t;
typedef struct {
    uint16_t type, id, refersTo;
    tv_t sent, received;
    uint32_t size;
} base_message_t;
struct netconn { int timeout_ms; };
static struct netconn conn = {.timeout_ms = 1000};
static int fail_serialize, writes, last_error;
static err_t write_error;
static size_t write_length = 34;

static void telemetry_event(int event, uint32_t reason) {
    assert(event == TELEMETRY_SYNC_WRITE_FAILED);
    last_error = reason;
}
static int base_message_serialize(base_message_t *header, char *data, uint32_t size) {
    assert(header->type == SNAPCAST_MESSAGE_TIME && size == BASE_MESSAGE_SIZE);
    assert(header->size == TIME_MESSAGE_SIZE && header->id == 42 && header->refersTo == 0);
    assert(header->sent.sec == 259200 && header->sent.usec == 123456);
    memset(data, 17, size);
    return fail_serialize;
}
static err_t netconn_write_partly(struct netconn *socket, const void *data, size_t size,
                                  int flags, size_t *written) {
    assert(socket == &conn && socket->timeout_ms && written && flags == NETCONN_COPY);
    assert(size == 34);
    for (size_t i = BASE_MESSAGE_SIZE; i < size; i++) assert(((const char *)data)[i] == 0);
    writes++;
    *written = write_length;
    return write_error;
}

''' + functions + r'''
int main(void) {
    int64_t now = INT64_C(259200123456);
    assert(send_time_sync(&conn, 42, now) == ERR_OK && writes == 1 && last_error == 0);
    write_length = 12;
    assert(send_time_sync(&conn, 42, now) == ERR_TIMEOUT && writes == 2 && last_error == 2);
    write_error = ERR_VAL;
    assert(send_time_sync(&conn, 42, now) == ERR_VAL && writes == 3 && last_error == 2);
    fail_serialize = 1;
    assert(send_time_sync(&conn, 42, now) == ERR_VAL && writes == 3 && last_error == 1);

    assert(receive_timeout_ms(false, 0, now) == 3000);
    assert(receive_timeout_ms(true, now + 10000, now) == 10);
    assert(receive_timeout_ms(true, now + 1001, now) == 2);
    assert(receive_timeout_ms(true, now, now) == 1);
    assert(receive_timeout_ms(true, now - 1, now) == 1);
    assert(receive_timeout_ms(true, now + 1000000, now) == 1000);
}
'''

with tempfile.TemporaryDirectory(prefix="time-sync-socket-") as folder:
    path = Path(folder) / "test.c"
    binary = Path(folder) / "test"
    path.write_text(source)
    subprocess.run(["cc", "-std=c11", "-Werror", str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Clock packet, short-write rejection and receive deadline checks passed")
