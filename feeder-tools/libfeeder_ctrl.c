/* libfeeder_ctrl.c - tiny preload shim for /userdata/feeder-local (uClibc-ng, ARM).
 *
 * Purpose: give the local backend (on the LAN server) on-demand control of the
 * feeder's built-in RTSP server (rtsp_demo on :554/live/0) without touching the
 * stock application logic. The shim starts a worker thread that long-polls the
 * backend once per ~0.7 s over the already-allowed feeder -> server HTTP path:
 *
 *   GET http://<backend>/feeder/rtsp/poll?cur=<0|1>&ret=<last ret>
 *   -> response body "1" (run RTSP) or "0" (stop RTSP)
 *
 * and calls the feeder's internal functions:
 *   rtsp_start(video=1, audio=0)   (Ghidra 0xe0614 -> ELF vaddr 0xd0614)
 *   rtsp_stop()                    (Ghidra 0xe0cf8 -> ELF vaddr 0xd0cf8)
 * in the main executable's PIE image.
 *
 * The backend keeps desired=1 only while a live viewer (MJPEG proxy / snapshot)
 * is active (plus a short idle grace period), so RTSP never holds the camera
 * permanently and stock PIR/event recording resumes when nobody is watching.
 *
 * Build: see build-feeder-ctrl.ps1. Only raw syscalls + uClibc pthread_create
 * (resolved from the already-loaded libc.so.0 at runtime).
 */
typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef int s32;
typedef long ssize_t;

/* ------------------------------------------------------------------ syscalls */
static inline long sc6(long n, long a, long b, long c, long d, long e, long f) {
    register long r7 __asm__("r7") = n;
    register long r0 __asm__("r0") = a;
    register long r1 __asm__("r1") = b;
    register long r2 __asm__("r2") = c;
    register long r3 __asm__("r3") = d;
    register long r4 __asm__("r4") = e;
    register long r5 __asm__("r5") = f;
    __asm__ volatile("svc #0"
                     : "+r"(r0)
                     : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7)
                     : "memory");
    return r0;
}
static long s_open(const char *p, long flags, long mode) { return sc6(5, (long)p, flags, mode, 0, 0, 0); } /* open */
static long s_read(long fd, void *buf, long n) { return sc6(3, fd, (long)buf, n, 0, 0, 0); }
static long s_write(long fd, const void *buf, long n) { return sc6(4, fd, (long)buf, n, 0, 0, 0); }
static long s_close(long fd) { return sc6(6, fd, 0, 0, 0, 0, 0); }
static long s_readlink(const char *p, char *buf, long n) { return sc6(85, (long)p, (long)buf, n, 0, 0, 0); }
static long s_socket(long domain, long type, long proto) { return sc6(281, domain, type, proto, 0, 0, 0); }
static long s_connect(long fd, const void *addr, long len) { return sc6(283, fd, (long)addr, len, 0, 0, 0); }
static long s_recv(long fd, void *buf, long n, long flags) { return sc6(291, fd, (long)buf, n, flags, 0, 0); }
static long s_setsockopt(long fd, long level, long opt, const void *val, long len) { return sc6(294, fd, level, opt, (long)val, len, 0); }
static long s_nanosleep(long sec, long nsec) { long ts[2]; ts[0] = sec; ts[1] = nsec; return sc6(162, (long)ts, 0, 0, 0, 0, 0); }

/* uClibc libc.so.0 symbol (already loaded by feeder-local) */
extern int pthread_create(unsigned int *thread, const void *attr, void *(*start_routine)(void *), void *arg);

static void sleep_ms(long ms) {
    while (ms > 0) {
        long chunk = ms > 1000 ? 1000 : ms;
        s_nanosleep(chunk / 1000, (chunk % 1000) * 1000000L);
        ms -= chunk;
    }
}

/* hidden so we never interpose uClibc's own memcpy/memset globally */
__attribute__((visibility("hidden"))) void *memcpy(void *dst, const void *src, unsigned long n) {
    u8 *d = (u8 *)dst; const u8 *s = (const u8 *)src;
    while (n--) *d++ = *s++;
    return dst;
}
__attribute__((visibility("hidden"))) void *memset(void *dst, int c, unsigned long n) {
    u8 *d = (u8 *)dst;
    while (n--) *d++ = (u8)c;
    return dst;
}

/* ------------------------------------------------------------------- logging */
static long str_len(const char *s) { long n = 0; while (s[n]) n++; return n; }
static void log_str(const char *s) {
    long fd = s_open("/tmp/feeder_ctrl.log", 1 | 64 | 1024 /* WRONLY|CREAT|APPEND */, 0644);
    if (fd < 0) return;
    s_write(fd, s, str_len(s));
    s_close(fd);
}
static void log_int(const char *prefix, long v) {
    char buf[96]; int i = 0;
    while (prefix[i] && i < 60) { buf[i] = prefix[i]; i++; }
    char tmp[24]; int j = 0; int neg = 0;
    if (v < 0) { neg = 1; v = -v; }
    if (v == 0) tmp[j++] = '0';
    while (v > 0) { tmp[j++] = (char)('0' + (v % 10)); v /= 10; }
    if (neg) buf[i++] = '-';
    while (j > 0) buf[i++] = tmp[--j];
    buf[i++] = '\n';
    long fd = s_open("/tmp/feeder_ctrl.log", 1 | 64 | 1024, 0644);
    if (fd >= 0) { s_write(fd, buf, i); s_close(fd); }
}

/* --------------------------------------------------------------- main base */
static int ends_with(const char *s, const char *suffix) {
    long ls = 0, lf = 0;
    while (s[ls]) ls++;
    while (suffix[lf]) lf++;
    if (lf > ls) return 0;
    for (long i = 0; i < lf; i++) if (s[ls - lf + i] != suffix[i]) return 0;
    return 1;
}
static int starts_with(const char *s, const char *prefix) {
    while (*prefix) { if (*s != *prefix) return 0; s++; prefix++; }
    return 1;
}
static int contains(const char *s, const char *needle) {
    for (; *s; s++) if (starts_with(s, needle)) return 1;
    return 0;
}
static int hexval(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}
static int parse_hex(const char *s, u32 *out) {
    u32 v = 0; int any = 0;
    for (;;) {
        int h = hexval(*s);
        if (h < 0) break;
        v = (v << 4) | (u32)h; s++; any = 1;
    }
    *out = v;
    return any;
}

/* First r-xp mapping of /userdata/feeder-local (file offset 0) starts at the
 * PIE load base. Returns 0 if not found. */
static u32 find_main_base(void) {
    long fd = s_open("/proc/self/maps", 0, 0);
    if (fd < 0) return 0;
    char line[320]; int len = 0; u32 result = 0;
    for (;;) {
        char c;
        long n = s_read(fd, &c, 1);
        if (n <= 0) break;
        if (c == '\n') {
            line[len] = 0;
            if (contains(line, "feeder-local") && contains(line, "r-xp")) {
                u32 start = 0;
                if (parse_hex(line, &start) && start) { result = start; break; }
            }
            len = 0;
        } else if (len < (int)sizeof(line) - 1) {
            line[len++] = c;
        }
    }
    s_close(fd);
    return result;
}

/* ------------------------------------------------------------- backend poll */
struct sockaddr_in {
    u16 sin_family;
    u8 sin_port[2];
    u8 sin_addr[4];
    u8 zero[8];
};
/* Documentation placeholder; override in /userdata/feeder_ctrl.conf (IP:PORT). */
static u8 g_ip[4] = { 192, 0, 2, 10 };
static u16 g_port = 8099;

static void load_config(void) {
    long fd = s_open("/userdata/feeder_ctrl.conf", 0, 0);
    if (fd < 0) return;
    char buf[96]; long n = s_read(fd, buf, sizeof(buf) - 1); s_close(fd);
    if (n <= 0) return;
    buf[n] = 0;
    /* skip whitespace */
    char *p = buf;
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    int oct[4];
    for (int i = 0; i < 4; i++) {
        if (*p < '0' || *p > '9') return;
        int v = 0;
        while (*p >= '0' && *p <= '9') { v = v * 10 + (*p - '0'); p++; }
        if (v > 255) return;
        oct[i] = v;
        if (i < 3) { if (*p != '.') return; p++; }
    }
    for (int i = 0; i < 4; i++) g_ip[i] = (u8)oct[i];
    while (*p == ' ' || *p == '\t') p++;
    if (*p == ':') {
        p++;
        int port = 0; int any = 0;
        while (*p >= '0' && *p <= '9') { port = port * 10 + (*p - '0'); p++; any = 1; }
        if (any && port > 0 && port < 65536) g_port = (u16)port;
    }
}

static long append_str(char *buf, long pos, long cap, const char *s) {
    while (*s && pos < cap - 1) buf[pos++] = *s++;
    buf[pos] = 0;
    return pos;
}
static long append_uint(char *buf, long pos, long cap, long v) {
    char tmp[24]; int j = 0;
    if (v < 0) { if (pos < cap - 1) buf[pos++] = '-'; v = -v; }
    if (v == 0) tmp[j++] = '0';
    while (v > 0) { tmp[j++] = (char)('0' + (v % 10)); v /= 10; }
    while (j > 0 && pos < cap - 1) buf[pos++] = tmp[--j];
    buf[pos] = 0;
    return pos;
}

/* Returns 1 if response parsed, 0 on error. *want = -1 unknown, 0 stop, 1 run. */
static int http_poll(int cur, int ret, int *want) {
    *want = -1;
    long fd = s_socket(2 /*AF_INET*/, 1 /*SOCK_STREAM*/, 0);
    if (fd < 0) return 0;
    long tv[4] = { 2, 0, 2, 0 }; /* tv_sec, tv_usec for SO_RCVTIMEO (20), SO_SNDTIMEO (21) */
    s_setsockopt(fd, 1 /*SOL_SOCKET*/, 20, &tv[0], 8);
    s_setsockopt(fd, 1, 21, &tv[2], 8);
    struct sockaddr_in sa;
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = 2; /* AF_INET (little-endian u16) */
    sa.sin_port[0] = (u8)(g_port >> 8);
    sa.sin_port[1] = (u8)(g_port & 0xff);
    sa.sin_addr[0] = g_ip[0]; sa.sin_addr[1] = g_ip[1]; sa.sin_addr[2] = g_ip[2]; sa.sin_addr[3] = g_ip[3];
    if (s_connect(fd, &sa, 16) < 0) { s_close(fd); return 0; }

    char req[256]; long pos = 0;
    pos = append_str(req, pos, sizeof(req), "GET /feeder/rtsp/poll?cur=");
    pos = append_uint(req, pos, sizeof(req), cur);
    pos = append_str(req, pos, sizeof(req), "&ret=");
    pos = append_uint(req, pos, sizeof(req), ret);
    pos = append_str(req, pos, sizeof(req), " HTTP/1.0\r\nHost: petivity-local\r\nConnection: close\r\n\r\n");
    if (s_write(fd, req, pos) != pos) { s_close(fd); return 0; }

    char resp[512]; long total = 0;
    for (;;) {
        long n = s_recv(fd, resp + total, (long)sizeof(resp) - 1 - total, 0);
        if (n <= 0) break;
        total += n;
        if (total >= (long)sizeof(resp) - 1) break;
    }
    s_close(fd);
    resp[total] = 0;
    if (total <= 0) return 0;
    /* find end of headers */
    long i;
    long body = -1;
    for (i = 0; i + 3 < total; i++) {
        if (resp[i] == '\r' && resp[i+1] == '\n' && resp[i+2] == '\r' && resp[i+3] == '\n') { body = i + 4; break; }
    }
    if (body < 0 || body >= total) return 0;
    i = body;
    while (i < total && (resp[i] == ' ' || resp[i] == '\r' || resp[i] == '\n' || resp[i] == '\t')) i++;
    if (i >= total) return 0;
    if (resp[i] == '1') { *want = 1; return 1; }
    if (resp[i] == '0') { *want = 0; return 1; }
    return 0;
}

/* --------------------------------------------------------------------- worker */
#define RTSP_START_OFF 0x000d0614u
#define RTSP_STOP_OFF  0x000d0cf8u

static void *worker(void *arg) {
    (void)arg;
    log_str("worker started\n");
    sleep_ms(20000); /* give feeder-local time to finish boot initialisation */
    load_config();
    u32 base = 0;
    for (int i = 0; i < 120 && !base; i++) {
        base = find_main_base();
        if (!base) sleep_ms(1000);
    }
    if (!base) { log_str("main base not found\n"); return 0; }
    log_str("base found\n");

    int running = 0;
    int fail_count = 0;
    long last_ret = 0;
    int fail_logged = 0;
    for (;;) {
        int want = -1;
        if (http_poll(running, (int)last_ret, &want)) {
            fail_count = 0;
            fail_logged = 0;
            if (want == 1 && !running) {
                long (*rtsp_start)(int, int) = (long (*)(int, int))(base + RTSP_START_OFF);
                last_ret = rtsp_start(1, 0);
                if (last_ret == 0) {
                    running = 1;
                    log_str("rtsp started\n");
                } else {
                    log_int("rtsp start failed ret=", last_ret);
                    sleep_ms(1500);
                }
            } else if (want == 0 && running) {
                long (*rtsp_stop)(void) = (long (*)(void))(base + RTSP_STOP_OFF);
                last_ret = rtsp_stop();
                running = 0;
                log_str("rtsp stopped\n");
            }
            sleep_ms(700);
        } else {
            fail_count++;
            if (running && fail_count >= 10) {
                /* Backend vanished while streaming: release the camera rather
                 * than holding it indefinitely. */
                long (*rtsp_stop)(void) = (long (*)(void))(base + RTSP_STOP_OFF);
                last_ret = rtsp_stop();
                running = 0;
                log_str("backend lost; rtsp stopped\n");
            }
            if (!fail_logged) { log_str("backend poll failed; retrying\n"); fail_logged = 1; }
            sleep_ms(2000);
        }
    }
    return 0;
}

/* ------------------------------------------------------------------ constructor */
__attribute__((constructor)) static void feeder_ctrl_init(void) {
    char exe[128];
    long n = s_readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (n <= 0) return;
    exe[n] = 0;
    if (!ends_with(exe, "feeder-local")) return; /* don't start in helper children */
    unsigned int tid = 0;
    int r = pthread_create(&tid, 0, worker, 0);
    if (r != 0) {
        /* retry once via raw clone is intentionally not attempted here; log for diagnosis */
        log_int("pthread_create failed=", r);
    }
}
