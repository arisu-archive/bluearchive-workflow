/* Freestanding AArch64 libc helpers compiled at runtime (0 relocations). */
typedef unsigned long u;
typedef unsigned char b;
/* Control block at ARENA+0x1000: 0=BRK 1=LIM 2=OOM 3=ERRNO 4=NKEY 5=TICK; +0x40=PHDR */
#define C(i) (*(volatile u *)(0x4000001000UL + (i) * 8))
#define F __attribute__((section(".text"), used, noinline))
#define S static inline __attribute__((always_inline))
S u tp_(void) { u v; __asm__("mrs %0, tpidr_el0" : "=r"(v)); return v; }
S void *al_(u al, u n) {
    if (al < 16) al = 16;
    u sz = n < 16 ? 16 : n, a = (C(0) + 16 + al - 1) & ~(al - 1);
    if (a < C(0) || sz > C(1) || a > C(1) - sz) { C(2) = 1; *(volatile u *)0 = 0; return 0; }
    *(u *)(a - 8) = n;
    C(0) = a + sz;
    return (void *)a;
}
S void *mv_(b *d, const b *s, u n) {
    if (d == s || !n) return d;
    if (d < s || d >= s + n) {
        u i = 0;
        for (; i + 8 <= n; i += 8) *(u *)(d + i) = *(const u *)(s + i);
        for (; i < n; i++) d[i] = s[i];
    } else { while (n--) d[n] = s[n]; }
    return d;
}
F u z_ret0(void) { return 0; }
F void *z_malloc(u n) { return al_(16, n); }
F void *z_calloc(u n, u m) {
    if (n && m > (~0UL / n)) { C(2) = 1; *(volatile u *)0 = 0; return 0; }
    return al_(16, n * m);
}
F void *z_realloc(b *p, u n) {
    b *q = (b *)al_(16, n);
    if (p && q) { u o = *(u *)(p - 8); mv_(q, p, o < n ? o : n); }
    return q;
}
F void *z_memalign(u al, u n) { return al_(al, n); }
F int z_posix_memalign(void **p, u al, u n) {
    if (al < 8 || (al & (al - 1))) return 22;
    *p = al_(al, n);
    return *p ? 0 : 12;
}
F void *z_memset(b *d, int c, u n) { for (u i = 0; i < n; i++) d[i] = (b)c; return d; }
F void *z_memmove(b *d, const b *s, u n) { return mv_(d, s, n); }
F int z_memcmp(const b *x, const b *y, u n) {
    for (u i = 0; i < n; i++) if (x[i] != y[i]) return (int)x[i] - (int)y[i];
    return 0;
}
F void *z_memchr(const b *s, int c, u n) {
    for (u i = 0; i < n; i++) if (s[i] == (b)c) return (void *)(s + i);
    return 0;
}
F u z_strlen(const b *s) { u i = 0; while (s[i]) i++; return i; }
F int z_strcmp(const b *x, const b *y) { while (*x && *x == *y) { x++; y++; } return (int)*x - (int)*y; }
F int z_strncmp(const b *x, const b *y, u n) {
    for (; n && *x && *x == *y; n--) { x++; y++; }
    return n ? (int)*x - (int)*y : 0;
}
F char *z_strcpy(char *d, const char *s) { char *r = d; while ((*d++ = *s++)) {} return r; }
F b *z_strncpy(b *d, const b *s, u n) {
    u i = 0;
    for (; i < n && s[i]; i++) d[i] = s[i];
    for (; i < n; i++) d[i] = 0;
    return d;
}
F u z_strlcpy(b *d, const b *s, u n) {
    u i = 0;
    if (n) { for (; i + 1 < n && s[i]; i++) d[i] = s[i]; d[i] = 0; }
    while (s[i]) i++;
    return i;
}
F void *z_strdup(const b *s) { u n = 0; while (s[n]) n++; b *p = (b *)al_(16, n + 1); return p ? mv_(p, s, n + 1) : 0; }
F void *z_strchr(const b *s, int c) { for (;; s++) { if (*s == (b)c) return (void *)s; if (!*s) return 0; } }
F void *z_strrchr(const b *s, int c) { const b *r = 0; for (;; s++) { if (*s == (b)c) r = s; if (!*s) return (void *)r; } }
F void *z_strstr(const b *h, const b *nd) {
    if (!*nd) return (void *)h;
    for (; *h; h++) { u i = 0; while (nd[i] && h[i] == nd[i]) i++; if (!nd[i]) return (void *)h; }
    return 0;
}
F void *z_bsearch(const void *k, const b *a, u n, u z, int (*c)(const void *, const void *)) {
    for (u l = 0; l < n;) {
        u m = l + ((n - l) >> 1); int r = c(k, a + m * z);
        if (!r) return (void *)(a + m * z);
        if (r < 0) n = m; else l = m + 1;
    }
    return 0;
}
F int *z___errno(void) { return (int *)0x4000001018UL; }
F u z_pthread_self(void) { return tp_(); }
F int z_pthread_equal(u a, u b_) { return a == b_; }
F int z_pthread_key_create(unsigned *k, void *dt) { (void)dt; u id = C(4); if (id >= 512) return 11; C(4) = id + 1; *k = (unsigned)id; return 0; }
F void *z_pthread_getspecific(unsigned k) { return k < 512 ? ((void **)(tp_() + 0x100))[k] : 0; }
F int z_pthread_setspecific(unsigned k, void *v) { if (k >= 512) return 22; ((void **)(tp_() + 0x100))[k] = v; return 0; }
F int z_pthread_once(int *c, void (*fn)(void)) { if (!*c) { *c = 2; fn(); } return 0; }
F int z_dl_iterate_phdr(int (*cb)(void *, u, void *), void *d) { return cb((void *)0x4000001040UL, 64, d); }
F u z_clock(void) { C(5) += 1000; return C(5); }
F int z_clock_gettime(int c, volatile u *ts) { (void)c; C(5) += 1000; ts[0] = 1700000000UL; ts[1] = C(5) % 1000000000UL; return 0; }
F int z_clock_getres(int c, volatile u *ts) { (void)c; ts[0] = 0; ts[1] = 1; return 0; }
F int z_gettimeofday(volatile u *tv, void *tz) { (void)tz; tv[0] = 1700000000UL; tv[1] = 0; return 0; }
F u z_time(u *t) { if (t) *t = 1700000000UL; return 1700000000UL; }
F int z_getpid(void) { return 4242; }
F int z_getpagesize(void) { return 4096; }
