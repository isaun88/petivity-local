/* Freestanding ARM (EABI) ptrace helper: invoke a function in a running process.
 *
 * Usage: arm_call <pid/tid> <func_addr> <cave_addr> <r0> <r1> [timeout_seconds]
 *   - attaches to <pid>, saves its registers
 *   - temporarily writes a UDF trap at <cave_addr> (must be 4-aligned, never executed)
 *   - sets r0, r1, lr=<cave_addr>, pc=<func_addr> and continues
 *   - waits for the UDF trap (SIGILL) which means the function returned
 *   - restores original registers, cave word and detaches
 *   - prints "ret=<r0>" on stdout
 *
 * Raw syscalls only; build:
 *   clang --target=armv7a-linux-gnueabihf -marm -O2 -nostdlib -ffreestanding \
 *         -fno-stack-protector -fno-builtin -fno-pic -Wl,-Ttext=0x10000 -Wl,-e,_start \
 *         -Wl,--build-id=none -o arm_call arm_call.c
 */
typedef unsigned int u32;
typedef int s32;

static long sc(long n, long a, long b, long c, long d, long e, long f) {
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

static long s_write(int fd, const void *buf, long len) { return sc(4, fd, (long)buf, len, 0, 0, 0); }
static long s_exit(int code) { return sc(1, code, 0, 0, 0, 0, 0); }
static long s_getpid(void) { return sc(20, 0, 0, 0, 0, 0, 0); }
static long s_ptrace(long req, long pid, long addr, long data) { return sc(26, req, pid, addr, data, 0, 0); }
static long s_wait4(long pid, int *status, long options, void *rusage) { return sc(114, pid, (long)status, options, (long)rusage, 0, 0); }
static long s_nanosleep(long sec, long nsec) { long ts[2]; ts[0] = sec; ts[1] = nsec; return sc(162, (long)ts, 0, 0, 0, 0, 0); }
static long s_kill(long pid, long sig) { return sc(37, pid, sig, 0, 0, 0, 0); }

static long s_strlen(const char *s) { long n = 0; while (s[n]) n++; return n; }
static void out(const char *s) { s_write(1, s, s_strlen(s)); }
static void outnum(long v) {
    char buf[24]; int i = 0;
    if (v < 0) { out("-"); v = -v; }
    if (v == 0) { out("0"); return; }
    while (v > 0) { buf[i++] = (char)('0' + (v % 10)); v /= 10; }
    char r[24]; int j = 0;
    while (i > 0) r[j++] = buf[--i];
    s_write(1, r, j);
}
static void outhex(u32 v) {
    char b[12]; int i;
    b[0] = '0'; b[1] = 'x';
    for (i = 0; i < 8; i++) {
        u32 d = (v >> (28 - 4 * i)) & 0xf;
        b[2 + i] = (char)(d < 10 ? '0' + d : 'a' + d - 10);
    }
    s_write(1, b, 10);
}
static long parse_long(const char *s) {
    long v = 0; int neg = 0;
    if (*s == '-') { neg = 1; s++; }
    if (s[0] == '0' && (s[1] == 'x' || s[1] == 'X')) {
        s += 2;
        for (;;) {
            char c = *s;
            if (c >= '0' && c <= '9') v = (v << 4) | (c - '0');
            else if (c >= 'a' && c <= 'f') v = (v << 4) | (c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') v = (v << 4) | (c - 'A' + 10);
            else break;
            s++;
        }
    } else {
        while (*s >= '0' && *s <= '9') { v = v * 10 + (*s - '0'); s++; }
    }
    return neg ? -v : v;
}

struct pt_regs { u32 uregs[18]; };

void *memcpy(void *dst, const void *src, unsigned long n) {
    unsigned char *d = (unsigned char *)dst; const unsigned char *s = (const unsigned char *)src;
    while (n--) *d++ = *s++;
    return dst;
}
void *memset(void *dst, int c, unsigned long n) {
    unsigned char *d = (unsigned char *)dst;
    while (n--) *d++ = (unsigned char)c;
    return dst;
}

#define PTRACE_PEEKDATA 2
#define PTRACE_POKEDATA 5
#define PTRACE_CONT 7
#define PTRACE_GETREGS 12
#define PTRACE_SETREGS 13
#define PTRACE_ATTACH 16
#define PTRACE_DETACH 17

#define SIGILL 4

static int timed_wait(long pid, int *status, long timeout_ms, int exit_on_stop) {
    long waited = 0;
    for (;;) {
        long r = s_wait4(pid, status, exit_on_stop ? 0 : 1 /*WNOHANG*/, 0);
        if (r == pid) return 0;
        if (r < 0) return -1;
        if (exit_on_stop) return -1; /* blocking call returned without child */
        if (waited >= timeout_ms) return 1;
        s_nanosleep(0, 5 * 1000 * 1000);
        waited += 5;
    }
}

int cmain(long *sp) {
    long argc = sp[0];
    char **argv = (char **)(sp + 1);
    if (argc < 6) {
        out("usage: arm_call <pid> <func_addr> <cave_addr> <r0> <r1> [timeout_s]\n");
        return 2;
    }
    long pid = parse_long(argv[1]);
    u32 func_addr = (u32)parse_long(argv[2]);
    u32 cave_addr = (u32)parse_long(argv[3]);
    long arg0 = parse_long(argv[4]);
    long arg1 = parse_long(argv[5]);
    long timeout_s = argc > 6 ? parse_long(argv[6]) : 15;

    int status = 0;
    if (s_ptrace(PTRACE_ATTACH, pid, 0, 0) != 0) { out("attach failed\n"); return 3; }
    if (timed_wait(pid, &status, 5000, 1) != 0) { out("no attach stop\n"); return 4; }

    struct pt_regs orig;
    if (s_ptrace(PTRACE_GETREGS, pid, 0, (long)&orig) != 0) { out("getregs failed\n"); s_ptrace(PTRACE_DETACH, pid, 0, 0); return 5; }
    out("attach pc="); outhex(orig.uregs[15]); out(" sp="); outhex(orig.uregs[13]);
    out(" lr="); outhex(orig.uregs[14]); out("\n");

    /* On ARM PTRACE_PEEKDATA returns 0/-errno and stores the word via the
     * 4th argument (generic_ptrace_peekdata); POKEDATA takes the value itself. */
    u32 orig_cave = 0;
    if (s_ptrace(PTRACE_PEEKDATA, pid, cave_addr, (long)&orig_cave) != 0) { out("peek cave failed\n"); s_ptrace(PTRACE_DETACH, pid, 0, 0); return 6; }
    out("cave orig="); outhex(orig_cave); out("\n");
    if (s_ptrace(PTRACE_POKEDATA, pid, cave_addr, 0xe7f000f0u) != 0) { out("poke cave failed\n"); s_ptrace(PTRACE_DETACH, pid, 0, 0); return 6; }

    struct pt_regs call = orig;
    call.uregs[0] = (u32)arg0;
    call.uregs[1] = (u32)arg1;
    call.uregs[2] = 0;
    call.uregs[3] = 0;
    call.uregs[12] = 0;
    call.uregs[14] = cave_addr;
    call.uregs[15] = func_addr;
    call.uregs[16] = (orig.uregs[16] & ~0x3fu) | 0x10u; /* User mode, IRQ/FIQ enabled */
    if (s_ptrace(PTRACE_SETREGS, pid, 0, (long)&call) != 0) { out("setregs failed\n"); s_ptrace(PTRACE_POKEDATA, pid, cave_addr, orig_cave); s_ptrace(PTRACE_DETACH, pid, 0, 0); return 7; }
    if (s_ptrace(PTRACE_CONT, pid, 0, 0) != 0) { out("cont failed\n"); s_ptrace(PTRACE_POKEDATA, pid, cave_addr, orig_cave); s_ptrace(PTRACE_DETACH, pid, 0, 0); return 8; }

    status = 0;
    int wr = timed_wait(pid, &status, timeout_s * 1000, 0);
    struct pt_regs after;
    after = orig;
    int trapped = 0;
    if (wr == 0) {
        s_ptrace(PTRACE_GETREGS, pid, 0, (long)&after);
        if ((status & 0xff) == 0x7f) {
            int sig = (status >> 8) & 0xff;
            out("stopped sig="); outnum(sig); out(" pc="); outhex(after.uregs[15]);
            out(" r0="); outnum((long)after.uregs[0]); out("\n");
            if (sig == SIGILL) trapped = 1;
        } else {
            out("not stopped status="); outhex((u32)status); out("\n");
        }
    } else {
        out("timeout\n");
    }

    /* restore */
    s_ptrace(PTRACE_POKEDATA, pid, cave_addr, orig_cave);
    s_ptrace(PTRACE_SETREGS, pid, 0, (long)&orig);
    s_ptrace(PTRACE_DETACH, pid, 0, 0);

    if (trapped) {
        out("ret="); outnum((long)after.uregs[0]); out("\n");
        return 0;
    }
    return 10;
}

__attribute__((naked)) void _start(void) {
    __asm__ volatile(
        "mov r0, sp\n"
        "bl cmain\n"
        "mov r7, #1\n"
        "svc #0\n"
    );
}
