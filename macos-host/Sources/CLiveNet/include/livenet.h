#pragma once
#include <stdint.h>
#include <zlib.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct Link Link;
typedef struct Listener Listener;

typedef struct {
    uint32_t kind;
    uint32_t id;
    uint64_t len;
    uint64_t took_us;
} LnInfo;

Link *ln_connect(const char *relay);
int64_t ln_probe(const char *relay);
Listener *ln_listen(uint16_t port);
Link *ln_accept(const Listener *l, uint64_t wait_ms);
uint32_t ln_send(const Link *l, uint32_t kind, const uint8_t *data, uint64_t len);
int32_t ln_recv(const Link *l, uint8_t *buf, uint64_t cap, uint64_t wait_us, LnInfo *info);
uint64_t ln_waiting(const Link *l);
uint64_t ln_rate(const Link *l);
uint64_t ln_rtt_us(const Link *l);
void ln_close(Link *l);

#ifdef __cplusplus
}
#endif
