typedef unsigned int u32;
static long sc6(long n, long a, long b, long c, long d, long e, long f) {
    register long r7 __asm__("r7") = n;
    register long r0 __asm__("r0") = a;
    register long r1 __asm__("r1") = b;
    register long r2 __asm__("r2") = c;
    register long r3 __asm__("r3") = d;
    register long r4 __asm__("r4") = e;
    register long r5 __asm__("r5") = f;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7) : "memory");
    return r0;
}
static long s_open(const char *p, long fl, long md) { return sc6(5, (long)p, fl, md, 0, 0, 0); }
static long s_write(long fd, const void *b, long n) { return sc6(4, fd, (long)b, n, 0, 0, 0); }
static long s_close(long fd) { return sc6(6, fd, 0, 0, 0, 0, 0); }
static long s_nanosleep(long s, long ns) { long ts[2] = { s, ns }; return sc6(162, (long)ts, 0, 0, 0, 0, 0); }
static void mark(const char *path, const char *text) {
    long fd = s_open(path, 1 | 64 | 1024, 0644);
    if (fd >= 0) { s_write(fd, text, 8); s_close(fd); }
}
extern int pthread_create(unsigned int *thread, const void *attr, void *(*start)(void *), void *arg);
static void *thr(void *arg) {
    (void)arg;
    mark("/tmp/preload_thread", "threadok");
    s_nanosleep(10, 0);
    return 0;
}
__attribute__((constructor)) static void init_test(void) {
    mark("/tmp/preload_test", "ctorok!!");
    unsigned int tid = 0;
    int r = pthread_create(&tid, 0, thr, 0);
    if (r != 0) mark("/tmp/preload_thread", "pthreaderr");
}
