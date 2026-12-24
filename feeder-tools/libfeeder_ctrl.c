/* libfeeder_ctrl.c - tiny preload shim for /userdata/feeder-local (uClibc-ng, ARM).
 *
 * Purpose: local backend control of a few feeder behaviours without touching
 * the stock application logic:
 *
 *  - On-demand RTSP (built-in rtsp_demo on :554/live/0): worker thread
 *    long-polls the backend over the already-allowed feeder -> server HTTP path
 *
 *      GET http://<backend>/feeder/rtsp/poll?cur=<0|1>&ret=<last ret>
 *      -> "1" or "0" (legacy 1-char answer), optional trailing ints:
 *         "<rtsp> <quiet_ir> <recording_led>\n"
 *
 *    and calls the feeder's internal functions
 *      rtsp_start(video=1, audio=0)   (Ghidra 0xe0614 -> ELF vaddr 0xd0614)
 *      rtsp_stop()                    (Ghidra 0xe0cf8 -> ELF vaddr 0xd0cf8)
 *    in the main executable's PIE image.
 *
 *  - Video quality: patches encoder profile 0 (the profile the RTSP and
 *    stock recording paths use; a 12-word table in writable .data at PIE +
 *    0x21f074) to a higher bitrate / tighter QP ceiling. Configurable with
 *    "video_kbps=1200" in /userdata/feeder_ctrl.conf.
 *
 *  - Quiet IR: the IR-cut filter solenoid (GPIO 40 = day, 41 = night) clicks
 *    whenever the firmware pulses it. Stock firmware pulses it on every camera
 *    open (auto day/night) and again on every close (forced day). uClibc-ng
 *    ignores LD_PRELOAD overrides of libc open/write, so instead we hook the
 *    feeder's own GPIO helper FUN_00084498(gpio, value) in memory (absolute
 *    jump + relocated-prologue trampoline). With quiet mode enabled (backend
 *    flag, default on) we mirror the camera LED state (GPIO 58) and IR-cut
 *    position, let only real day<->night changes through while the camera is
 *    open, and suppress the close-time reset pulse. The IR fill light (GPIO
 *    100) is untouched.
 *
 *  - Recording indicator: while the backend says a recording is active, the
 *    camera LED (GPIO 58, single green LED) fades in/out with software PWM.
 *    It is restored to the feeder's own on/off state afterwards.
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
static long s_mmap2(long addr, long len, long prot, long flags, long fd, long offset) { return sc6(192, addr, len, prot, flags, fd, offset); }
static long s_mprotect(long addr, long len, long prot) { return sc6(125, addr, len, prot, 0, 0, 0); }
static void s_cacheflush(long start, long end) { sc6(0xf0002, start, end, 0, 0, 0, 0); }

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
static u8 g_ip[4] = { 192, 0, 2, 10 };
static u16 g_port = 8099;
static int g_video_kbps = 1200; /* encoder profile 0 target (kbps) */

static void parse_kbps(const char *buf) {
    for (long i = 0; buf[i]; i++) {
        if (starts_with(buf + i, "video_kbps=")) {
            const char *p = buf + i + 11;
            int v = 0, any = 0;
            while (*p >= '0' && *p <= '9') {
                v = v * 10 + (*p - '0');
                p++; any = 1;
                if (v > 100000) break;
            }
            if (any) {
                if (v < 400) v = 400;
                if (v > 4000) v = 4000;
                g_video_kbps = v;
            }
        }
    }
}

static void load_config(void) {
    long fd = s_open("/userdata/feeder_ctrl.conf", 0, 0);
    if (fd < 0) return;
    char buf[256]; long n = s_read(fd, buf, sizeof(buf) - 1); s_close(fd);
    if (n <= 0) return;
    buf[n] = 0;
    parse_kbps(buf);
    /* first token: backend IP[:PORT] */
    char *p = buf;
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    int oct[4]; int ok = 1;
    for (int i = 0; i < 4 && ok; i++) {
        if (*p < '0' || *p > '9') { ok = 0; break; }
        int v = 0;
        while (*p >= '0' && *p <= '9') { v = v * 10 + (*p - '0'); p++; }
        if (v > 255) { ok = 0; break; }
        oct[i] = v;
        if (i < 3) { if (*p != '.') { ok = 0; break; } p++; }
    }
    if (!ok) return;
    while (*p == ' ' || *p == '\t') p++;
    int port = 0;
    if (*p == ':') {
        p++;
        int any = 0;
        while (*p >= '0' && *p <= '9') { port = port * 10 + (*p - '0'); p++; any = 1; }
        if (any && port > 0 && port < 65536) g_port = (u16)port;
    }
    for (int i = 0; i < 4; i++) g_ip[i] = (u8)oct[i];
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

/* Returns 1 if response parsed, 0 on error.
 * *want = 0/1 (RTSP demand); *quiet, *rec = -1 when the backend did not send
 * the optional flags (older backend / short answer). */
static int http_poll(int cur, int ret, int *want, int *quiet, int *rec, int *night) {
    *want = 0; *quiet = -1; *rec = -1; *night = -1;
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
    int first = 0, any = 0;
    while (i < total && resp[i] >= '0' && resp[i] <= '9') { first = first * 10 + (resp[i] - '0'); i++; any = 1; }
    if (!any) return 0;
    *want = first ? 1 : 0;
    int vals[3] = { -1, -1, -1 };
    for (int k = 0; k < 3; k++) {
        while (i < total && (resp[i] == ' ' || resp[i] == '\t')) i++;
        int v = 0, a = 0;
        while (i < total && resp[i] >= '0' && resp[i] <= '9') { v = v * 10 + (resp[i] - '0'); i++; a = 1; }
        if (!a) break;
        vals[k] = v;
    }
    *quiet = vals[0] < 0 ? -1 : (vals[0] ? 1 : 0);
    *rec = vals[1] < 0 ? -1 : (vals[1] ? 1 : 0);
    *night = vals[2]; /* 0 auto, 1 on/night, 2 off/day (kept as-is) */
    return 1;
}

/* ------------------------------------------------------ encoder profile patch */
/* Runtime (PIE base + 0x21f074) = writable .data table of 3 profiles x 12 u32:
 *   [0] bitrate param (kbps = v*3000/10000), [1] min bitrate param,
 *   [2] GOP seconds (frames = v*24), [3]/[4] unused here,
 *   [5] frame min I QP, [6] frame min P QP, [7] frame max I QP, [8] frame max P QP,
 *   [9] H264 trans mode, [10] deBreath enable, [11] deBreath strength.
 * RTSP and stock recording both call venc_h264_init(0) -> entry 0. */
#define VIDEO_PROFILE0_OFF 0x0021f074u
static void patch_video_profile(u32 base) {
    volatile u32 *t = (volatile u32 *)(base + VIDEO_PROFILE0_OFF);
    u32 kbps = (u32)g_video_kbps;
    if (kbps < 400) kbps = 400;
    if (kbps > 4000) kbps = 4000;
    u32 p0 = (kbps * 10000u) / 3000u;
    u32 min_kbps = (kbps * 40u) / 100u;
    u32 p1 = (min_kbps * 10000u) / 3000u;
    t[0] = p0;      /* target = max bitrate (kbps) */
    t[1] = p1;      /* min bitrate */
    t[2] = 1;       /* GOP 1 s (24 frames) */
    t[5] = 21;      /* frame min I QP  (stock 27) */
    t[6] = 22;      /* frame min P QP  (stock 28) */
    t[7] = 30;      /* frame max I QP  (stock 36) */
    t[8] = 36;      /* frame max P QP  (stock 42) */
    u32 rb = (t[0] * 3000u) / 10000u;
    log_int("video profile 0 bitrate kbps=", (long)rb);
}

/* ------------------------------------------- firmware entry hooks (ARM mode) */
/* uClibc-ng does not interpose libc functions via LD_PRELOAD, so we hook the
 * feeder's own functions in memory. For each target we copy its first two
 * (non-PC-relative) prologue instructions into an RWX trampoline that ends in
 * an absolute jump back to fn+8, then overwrite the entry with
 *   ldr pc, [pc, #-4] ; .word hook_fn
 * Hooks:
 *  - FUN_00084498(gpio, value) -> bool: every GPIO write in the feeder.
 *    Tracks the camera LED / IR-cut writes and suppresses redundant IR-cut
 *    pulses in quiet mode.
 *  - FUN_00039ff0() -> bool day/night decision (1=day, 0=night): returns the
 *    manual night-vision override (0 auto, 1 force night/on, 2 force day/off)
 *    so camera_manager applies it via the stock day/night pipeline. */
#define GPIO_SET_OFF 0x00074498u
#define DAY_NIGHT_OFF 0x00029ff0u

static volatile int g_quiet = 1;       /* quiet IR mode (backend flag, default on) */
static volatile int g_ir_state = -1;   /* IR-cut position: -1 unknown, 0 night, 1 day */
static volatile int g_led_cmd = 0;     /* feeder's last camera LED (gpio58) value */
static volatile int g_rec_fade = 0;    /* backend says recording is active */
static volatile int g_night_mode = 0;  /* night vision: 0 auto, 1 on (night), 2 off (day) */
static long (*g_gpio_set_orig)(int gpio, int val) = 0;
static int (*g_day_night_orig)(void) = 0;

static void log_ir_quiet(const char *what, int req) {
    char b[112]; long p = 0;
    p = append_str(b, p, sizeof(b), "ir quiet: ");
    p = append_str(b, p, sizeof(b), what);
    p = append_str(b, p, sizeof(b), req ? " day" : " night");
    p = append_str(b, p, sizeof(b), " (state=");
    p = append_str(b, p, sizeof(b), g_ir_state < 0 ? "?" : (g_ir_state ? "day" : "night"));
    p = append_str(b, p, sizeof(b), " led=");
    p = append_str(b, p, sizeof(b), g_led_cmd ? "on" : "off");
    p = append_str(b, p, sizeof(b), ")\n");
    log_str(b);
}

/* 1 = let the IR-cut write through, 0 = swallow it (still reports success).
 * GPIO 40 '1' pulses the filter to day, GPIO 41 '1' pulses it to night; the
 * firmware always follows with '0' writes to release the coil. */
static int ir_allow_write(int gpio, int bit) {
    if (!bit) return 1; /* coil release / '0' writes always pass */
    int req = (gpio == 40) ? 1 : 0;
    if (!g_quiet) {
        g_ir_state = req;
        return 1;
    }
    /* Camera closed (LED off): this is the close-time/init forced-day pulse or
     * a force-close reset; the next open applies the sensor-selected mode. */
    if (!g_led_cmd) { log_ir_quiet("suppress", req); return 0; }
    if (g_ir_state == req) { log_ir_quiet("suppress", req); return 0; }
    g_ir_state = req;
    log_ir_quiet("allow", req);
    return 1;
}

static long hook_gpio_set(int gpio, int val) {
    if (!g_gpio_set_orig) return 1;
    if (gpio == 58) {
        g_led_cmd = val ? 1 : 0;
    } else if (gpio == 40 || gpio == 41) {
        if (!ir_allow_write(gpio, val ? 1 : 0)) return 1; /* pretend success */
    }
    return g_gpio_set_orig(gpio, val);
}

static void *make_trampoline(u32 resume_at, u32 ins0, u32 ins1) {
    long page = s_mmap2(0, 4096, 7 /*RWX*/, 0x22 /*PRIVATE|ANON*/, -1, 0);
    /* Valid 32-bit user addresses can look negative as signed long; mmap
     * errors are -1..-4095 (i.e. 0xfffff001..0xffffffff unsigned). */
    if ((unsigned long)page >= 0xfffff000u) return 0;
    volatile u32 *tr = (volatile u32 *)page;
    tr[0] = ins0;
    tr[1] = ins1;
    tr[2] = 0xE51FF004u; /* ldr pc, [pc, #-4] */
    tr[3] = resume_at;   /* -> original body after the relocated prologue */
    s_cacheflush(page, page + 16);
    return (void *)page;
}

static int patch_entry(u32 fn, void *hook_fn) {
    u32 pg = fn & ~4095u;
    if (s_mprotect(pg, 4096, 7 /*RWX*/) != 0) return 0;
    volatile u32 *ins = (volatile u32 *)fn;
    ins[0] = 0xE51FF004u; /* ldr pc, [pc, #-4] */
    ins[1] = (u32)(unsigned long)hook_fn;
    s_cacheflush(fn, fn + 8);
    s_mprotect(pg, 4096, 5 /*R|X*/);
    return 1;
}

static int install_gpio_hook(u32 base) {
    u32 fn = base + GPIO_SET_OFF;
    g_gpio_set_orig = (long (*)(int, int))make_trampoline(fn + 8, 0xE92D4810u /*push {r4,r11,lr}*/, 0xE28DB008u /*add r11,sp,#8*/);
    if (!g_gpio_set_orig) { log_str("gpio hook: trampoline failed\n"); return 0; }
    if (!patch_entry(fn, (void *)&hook_gpio_set)) { log_str("gpio hook: mprotect failed\n"); return 0; }
    return 1;
}

/* Night vision override: FUN_00039ff0 returns 1 for day, 0 for night. */
static long hook_day_night(void) {
    if (g_night_mode == 1) return 0; /* ON -> force night/IR mode */
    if (g_night_mode == 2) return 1; /* OFF -> force day/color mode */
    if (!g_day_night_orig) return 1;
    return g_day_night_orig() ? 1 : 0;
}

static int install_day_night_hook(u32 base) {
    u32 fn = base + DAY_NIGHT_OFF;
    g_day_night_orig = (int (*)(void))make_trampoline(fn + 8, 0xE92D4800u /*push {r11,lr}*/, 0xE28DB004u /*add r11,sp,#4*/);
    if (!g_day_night_orig) { log_str("day/night hook: trampoline failed\n"); return 0; }
    if (!patch_entry(fn, (void *)&hook_day_night)) { log_str("day/night hook: mprotect failed\n"); return 0; }
    return 1;
}

/* ----------------------------------------------------- recording LED fade thread */
static void led_hw_write(int on) {
    long fd = s_open("/sys/class/gpio/gpio58/value", 1 /*O_WRONLY*/, 0);
    if (fd < 0) return;
    char c = on ? '1' : '0';
    s_write(fd, &c, 1);
    s_close(fd);
}

static void *fade_worker(void *arg) {
    (void)arg;
    int was = 0;
    for (;;) {
        if (!g_rec_fade || g_led_cmd != 1) {
            if (was) {
                led_hw_write(g_led_cmd ? 1 : 0);
                log_str("led fade: stop\n");
                was = 0;
            }
            sleep_ms(30);
            continue;
        }
        if (!was) { was = 1; log_str("led fade: start\n"); }
        /* 2.0 s breathing cycle: 0.8 s fade in, 0.2 s hold, 0.8 s fade out, 0.2 s off.
         * PWM at 100 Hz (10 ms tick, 1 ms resolution) via the sysfs value file. */
        for (int t = 0; t < 2000; t += 10) {
            if (!g_rec_fade || g_led_cmd != 1) break;
            int bright;
            if (t < 800) bright = (t * 100) / 800;
            else if (t < 1000) bright = 100;
            else if (t < 1800) bright = ((1800 - t) * 100) / 800;
            else bright = 0;
            int on_ms = (bright * 10 + 50) / 100;
            if (on_ms >= 10) {
                led_hw_write(1); sleep_ms(10);
            } else if (on_ms <= 0) {
                led_hw_write(0); sleep_ms(10);
            } else {
                led_hw_write(1); sleep_ms(on_ms);
                led_hw_write(0); sleep_ms(10 - on_ms);
            }
        }
    }
    return 0;
}

/* --------------------------------------------------------------------- worker */
#define RTSP_START_OFF 0x000d0614u
#define RTSP_STOP_OFF  0x000d0cf8u

static void *worker(void *arg) {
    (void)arg;
    log_str("worker started\n");
    unsigned int fade_tid = 0;
    pthread_create(&fade_tid, 0, fade_worker, 0);
    load_config();
    u32 base = 0;
    for (int i = 0; i < 480 && !base; i++) {
        base = find_main_base();
        if (!base) sleep_ms(250);
    }
    if (!base) { log_str("main base not found\n"); return 0; }
    log_str("base found\n");
    if (install_gpio_hook(base)) log_str("gpio hook installed\n");
    else log_str("gpio hook FAILED\n");
    if (install_day_night_hook(base)) log_str("day/night hook installed\n");
    else log_str("day/night hook FAILED\n");
    patch_video_profile(base);
    log_int("video profile configured kbps=", g_video_kbps);
    sleep_ms(20000); /* give feeder-local time to finish boot initialisation */

    int running = 0;
    int fail_count = 0;
    long last_ret = 0;
    int fail_logged = 0;
    for (;;) {
        int want = -1, quiet = -1, rec = -1, night = -1;
        if (http_poll(running, (int)last_ret, &want, &quiet, &rec, &night)) {
            fail_count = 0;
            fail_logged = 0;
            if (quiet >= 0 && (quiet != 0) != (g_quiet != 0)) {
                g_quiet = quiet ? 1 : 0;
                log_str(g_quiet ? "quiet ir: enabled\n" : "quiet ir: disabled\n");
            }
            if (rec >= 0) g_rec_fade = rec ? 1 : 0;
            if (night >= 0 && night != g_night_mode) {
                g_night_mode = night;
                log_int("night vision mode=", night);
            }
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
