#if !defined(__APPLE__)
#define _POSIX_C_SOURCE 200809L
#endif
#include <errno.h>
#include <fcntl.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#if defined(__APPLE__)
#include <CommonCrypto/CommonDigest.h>
#endif

static int has_nul(const uint8_t *p, size_t n) {
    return (n > 0 && p != NULL && memchr(p, 0, n) != NULL) ? 1 : 0;
}

static char *dup_cstr(const uint8_t *p, size_t n) {
    char *s = (char *)malloc(n + 1);
    if (!s) return NULL;
    if (n > 0 && p) memcpy(s, p, n);
    s[n] = '\0';
    return s;
}

static void to_hex_lower(const uint8_t digest[32], uint8_t *out_hex) {
    static const char hex[] = "0123456789abcdef";
    for (int i = 0; i < 32; ++i) {
        out_hex[i * 2] = (uint8_t)hex[(digest[i] >> 4) & 0xF];
        out_hex[i * 2 + 1] = (uint8_t)hex[digest[i] & 0xF];
    }
}

static int set_cloexec(int fd) {
    int f = fcntl(fd, F_GETFD);
    return (f < 0) ? -1 : fcntl(fd, F_SETFD, f | FD_CLOEXEC);
}

static ssize_t read_exact(int fd, void *dst, size_t n) {
    uint8_t *p = (uint8_t *)dst;
    size_t got = 0;
    while (got < n) {
        ssize_t r = read(fd, p + got, n - got);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) break;
        got += (size_t)r;
    }
    return (ssize_t)got;
}

int32_t fp_sys_spawn_breakaway(
    const uint8_t *prog_ptr, size_t prog_len,
    const uint8_t *args_ptr, size_t args_len, uint32_t argc,
    const uint8_t *cwd_ptr, size_t cwd_len,
    uint32_t *out_pid, size_t out_pid_len,
    int64_t *out_err, size_t out_err_len
) {
    if (!out_pid || out_pid_len < 1 || !out_err || out_err_len < 1) return -1;
    *out_pid = 0;
    *out_err = 0;
    if (!prog_ptr || prog_len == 0 || has_nul(prog_ptr, prog_len) || has_nul(cwd_ptr, cwd_len)) {
        *out_err = EINVAL;
        return -1;
    }
    char **argv = (char **)calloc((size_t)argc + 2, sizeof(char *));
    char *cwd = (cwd_len > 0) ? dup_cstr(cwd_ptr, cwd_len) : NULL;
    if (!argv || (cwd_len > 0 && !cwd)) { *out_err = ENOMEM; free(argv); free(cwd); return -1; }
    argv[0] = dup_cstr(prog_ptr, prog_len);
    int ok = (argv[0] != NULL);
    size_t off = 0;
    for (uint32_t i = 0; ok && i < argc; ++i) {
        if (!args_ptr || off > args_len) { *out_err = EINVAL; ok = 0; break; }
        const uint8_t *end = (const uint8_t *)memchr(args_ptr + off, 0, args_len - off);
        if (!end) { *out_err = EINVAL; ok = 0; break; }
        size_t alen = (size_t)(end - (args_ptr + off));
        argv[i + 1] = dup_cstr(args_ptr + off, alen);
        off = (size_t)(end - args_ptr) + 1;
        if (!argv[i + 1]) { *out_err = ENOMEM; ok = 0; }
    }
    int pid_pipe[2] = {-1, -1};
    int err_pipe[2] = {-1, -1};
    if (!ok || pipe(pid_pipe) != 0 || pipe(err_pipe) != 0 ||
        set_cloexec(pid_pipe[0]) != 0 || set_cloexec(pid_pipe[1]) != 0 ||
        set_cloexec(err_pipe[0]) != 0 || set_cloexec(err_pipe[1]) != 0) {
        if (*out_err == 0) *out_err = errno ? errno : ENOMEM;
        for (uint32_t i = 0; i <= argc; ++i) free(argv[i]);
        free(argv); free(cwd);
        for (int i = 0; i < 2; ++i) {
            if (pid_pipe[i] >= 0) close(pid_pipe[i]);
            if (err_pipe[i] >= 0) close(err_pipe[i]);
        }
        return -1;
    }
    pid_t mid = fork();
    if (mid < 0) {
        *out_err = errno;
        for (uint32_t i = 0; i <= argc; ++i) free(argv[i]);
        free(argv); free(cwd);
        close(pid_pipe[0]); close(pid_pipe[1]); close(err_pipe[0]); close(err_pipe[1]);
        return -1;
    }
    if (mid == 0) {
        close(pid_pipe[0]);
        close(err_pipe[0]);
        if (setsid() < 0) {
            int e = errno; (void)write(err_pipe[1], &e, sizeof(e)); _exit(127);
        }
        if (cwd && chdir(cwd) != 0) {
            int e = errno; (void)write(err_pipe[1], &e, sizeof(e)); _exit(127);
        }
        pid_t grand = fork();
        if (grand < 0) {
            int e = errno; (void)write(err_pipe[1], &e, sizeof(e)); _exit(127);
        }
        if (grand > 0) {
            uint32_t gpid = (uint32_t)grand;
            (void)write(pid_pipe[1], &gpid, sizeof(gpid));
            _exit(0);
        }
        close(pid_pipe[1]);
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            (void)dup2(devnull, STDIN_FILENO);
            (void)dup2(devnull, STDOUT_FILENO);
            (void)dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) close(devnull);
        }
        execvp(argv[0], argv);
        int e = errno;
        (void)write(err_pipe[1], &e, sizeof(e));
        _exit(127);
    }
    close(pid_pipe[1]);
    close(err_pipe[1]);
    int st = 0;
    while (waitpid(mid, &st, 0) < 0 && errno == EINTR) {}
    uint32_t gpid = 0;
    int child_err = 0;
    ssize_t rn_pid = read_exact(pid_pipe[0], &gpid, sizeof(gpid));
    ssize_t rn_err = read_exact(err_pipe[0], &child_err, sizeof(child_err));
    close(pid_pipe[0]);
    close(err_pipe[0]);
    for (uint32_t i = 0; i <= argc; ++i) free(argv[i]);
    free(argv); free(cwd);
    if (rn_err == (ssize_t)sizeof(child_err)) { *out_err = child_err; return -1; }
    if (rn_pid != (ssize_t)sizeof(gpid) || gpid == 0) { *out_err = ECHILD; return -1; }
    *out_pid = gpid;
    return 0;
}

int32_t fp_sys_disk_free_bytes(
    const uint8_t *path_ptr, size_t path_len,
    uint64_t *out_bytes, size_t out_bytes_len,
    int64_t *out_err, size_t out_err_len
) {
    if (!out_bytes || out_bytes_len < 1 || !out_err || out_err_len < 1) return -1;
    *out_bytes = 0;
    *out_err = 0;
    if (!path_ptr || path_len == 0 || has_nul(path_ptr, path_len)) { *out_err = EINVAL; return -1; }
    char *cpath = dup_cstr(path_ptr, path_len);
    if (!cpath) { *out_err = ENOMEM; return -1; }
    struct statvfs st;
    int rc = statvfs(cpath, &st);
    int saved = errno;
    free(cpath);
    if (rc != 0) { *out_err = saved; return -1; }
    uint64_t unit = st.f_frsize ? (uint64_t)st.f_frsize : (uint64_t)st.f_bsize;
    *out_bytes = (uint64_t)st.f_bavail * unit;
    return 0;
}

#if !defined(__APPLE__)
typedef struct { uint32_t s[8]; uint64_t n; uint8_t buf[64]; } Sha256Ctx;
static const uint32_t K256[64] = {
    0x428a2f98u,0x71374491u,0xb5c0fbcfu,0xe9b5dba5u,0x3956c25bu,0x59f111f1u,0x923f82a4u,0xab1c5ed5u,
    0xd807aa98u,0x12835b01u,0x243185beu,0x550c7dc3u,0x72be5d74u,0x80deb1feu,0x9bdc06a7u,0xc19bf174u,
    0xe49b69c1u,0xefbe4786u,0x0fc19dc6u,0x240ca1ccu,0x2de92c6fu,0x4a7484aau,0x5cb0a9dcu,0x76f988dau,
    0x983e5152u,0xa831c66du,0xb00327c8u,0xbf597fc7u,0xc6e00bf3u,0xd5a79147u,0x06ca6351u,0x14292967u,
    0x27b70a85u,0x2e1b2138u,0x4d2c6dfcu,0x53380d13u,0x650a7354u,0x766a0abbu,0x81c2c92eu,0x92722c85u,
    0xa2bfe8a1u,0xa81a664bu,0xc24b8b70u,0xc76c51a3u,0xd192e819u,0xd6990624u,0xf40e3585u,0x106aa070u,
    0x19a4c116u,0x1e376c08u,0x2748774cu,0x34b0bcb5u,0x391c0cb3u,0x4ed8aa4au,0x5b9cca4fu,0x682e6ff3u,
    0x748f82eeu,0x78a5636fu,0x84c87814u,0x8cc70208u,0x90befffau,0xa4506cebu,0xbef9a3f7u,0xc67178f2u
};
static uint32_t ror32(uint32_t x, unsigned n) { return (x >> n) | (x << (32 - n)); }
static void sha256_block(uint32_t s[8], const uint8_t b[64]) {
    uint32_t w[64], a=s[0], bb=s[1], c=s[2], d=s[3], e=s[4], f=s[5], g=s[6], h=s[7];
    for (int i = 0; i < 16; ++i)
        w[i] = ((uint32_t)b[i*4]<<24)|((uint32_t)b[i*4+1]<<16)|((uint32_t)b[i*4+2]<<8)|b[i*4+3];
    for (int i = 16; i < 64; ++i)
        w[i] = w[i-16] + (ror32(w[i-15],7)^ror32(w[i-15],18)^(w[i-15]>>3))
             + w[i-7] + (ror32(w[i-2],17)^ror32(w[i-2],19)^(w[i-2]>>10));
    for (int i = 0; i < 64; ++i) {
        uint32_t t1 = h + (ror32(e,6)^ror32(e,11)^ror32(e,25)) + ((e&f)^((~e)&g)) + K256[i] + w[i];
        uint32_t t2 = (ror32(a,2)^ror32(a,13)^ror32(a,22)) + ((a&bb)^(a&c)^(bb&c));
        h=g; g=f; f=e; e=d+t1; d=c; c=bb; bb=a; a=t1+t2;
    }
    s[0]+=a; s[1]+=bb; s[2]+=c; s[3]+=d; s[4]+=e; s[5]+=f; s[6]+=g; s[7]+=h;
}
static void sha256_init(Sha256Ctx *ctx) {
    static const uint32_t iv[8] = {
        0x6a09e667u,0xbb67ae85u,0x3c6ef372u,0xa54ff53au,0x510e527fu,0x9b05688cu,0x1f83d9abu,0x5be0cd19u
    };
    memcpy(ctx->s, iv, sizeof(iv)); ctx->n = 0;
}
static void sha256_update(Sha256Ctx *ctx, const uint8_t *p, size_t len) {
    size_t fill = (size_t)(ctx->n & 63u);
    ctx->n += len;
    if (fill && fill + len >= 64) {
        memcpy(ctx->buf + fill, p, 64 - fill); sha256_block(ctx->s, ctx->buf);
        p += 64 - fill; len -= 64 - fill; fill = 0;
    }
    while (len >= 64) { sha256_block(ctx->s, p); p += 64; len -= 64; }
    if (len > 0) memcpy(ctx->buf + fill, p, len);
}
static void sha256_final(Sha256Ctx *ctx, uint8_t out[32]) {
    uint64_t bits = ctx->n * 8u;
    uint8_t pad = 0x80u;
    sha256_update(ctx, &pad, 1);
    uint8_t z[64] = {0};
    size_t rem = (size_t)(ctx->n & 63u);
    size_t zlen = (rem <= 56) ? (56 - rem) : (120 - rem);
    if (zlen > 0) sha256_update(ctx, z, zlen);
    uint8_t lenb[8];
    for (int i = 0; i < 8; ++i) lenb[i] = (uint8_t)(bits >> (56 - i * 8));
    sha256_update(ctx, lenb, 8);
    for (int i = 0; i < 8; ++i) {
        out[i*4]=(uint8_t)(ctx->s[i]>>24); out[i*4+1]=(uint8_t)(ctx->s[i]>>16);
        out[i*4+2]=(uint8_t)(ctx->s[i]>>8); out[i*4+3]=(uint8_t)ctx->s[i];
    }
}
#endif

int32_t fp_sys_sha256_bytes(
    const uint8_t *data_ptr, size_t data_len,
    uint8_t *out_hex, size_t out_hex_len,
    int64_t *out_err, size_t out_err_len
) {
    if (!out_err || out_err_len < 1) return -1;
    *out_err = 0;
    if (!out_hex || out_hex_len < 64 || (data_len > 0 && !data_ptr)) { *out_err = EINVAL; return -1; }
    uint8_t digest[32];
#if defined(__APPLE__)
    CC_SHA256_CTX ctx;
    CC_SHA256_Init(&ctx);
    size_t off = 0;
    while (off < data_len) {
        size_t rem = data_len - off;
        CC_LONG chunk = (rem > 0x40000000ULL) ? 0x40000000U : (CC_LONG)rem;
        CC_SHA256_Update(&ctx, data_ptr + off, chunk);
        off += chunk;
    }
    CC_SHA256_Final(digest, &ctx);
#else
    Sha256Ctx ctx;
    sha256_init(&ctx);
    if (data_len > 0) sha256_update(&ctx, data_ptr, data_len);
    sha256_final(&ctx, digest);
#endif
    to_hex_lower(digest, out_hex);
    return 0;
}

int32_t fp_sys_sha256_file(
    const uint8_t *path_ptr, size_t path_len,
    uint8_t *out_hex, size_t out_hex_len,
    int64_t *out_err, size_t out_err_len
) {
    if (!out_err || out_err_len < 1) return -1;
    *out_err = 0;
    if (!path_ptr || path_len == 0 || has_nul(path_ptr, path_len) || !out_hex || out_hex_len < 64) {
        *out_err = EINVAL; return -1;
    }
    char *cpath = dup_cstr(path_ptr, path_len);
    if (!cpath) { *out_err = ENOMEM; return -1; }
    int fd = open(cpath, O_RDONLY);
    int saved = errno;
    free(cpath);
    if (fd < 0) { *out_err = saved; return -1; }
    uint8_t *buf = (uint8_t *)malloc(65536);
    if (!buf) { close(fd); *out_err = ENOMEM; return -1; }
    uint8_t digest[32];
#if defined(__APPLE__)
    CC_SHA256_CTX ctx;
    CC_SHA256_Init(&ctx);
#else
    Sha256Ctx ctx;
    sha256_init(&ctx);
#endif
    ssize_t n = 0;
    int rerr = 0;
    for (;;) {
        n = read(fd, buf, 65536);
        if (n > 0) {
#if defined(__APPLE__)
            CC_SHA256_Update(&ctx, buf, (CC_LONG)n);
#else
            sha256_update(&ctx, buf, (size_t)n);
#endif
            continue;
        }
        if (n == 0) break;
        if (errno == EINTR) continue;
        rerr = errno;
        break;
    }
    free(buf);
    close(fd);
    if (rerr != 0) { *out_err = rerr; return -1; }
#if defined(__APPLE__)
    CC_SHA256_Final(digest, &ctx);
#else
    sha256_final(&ctx, digest);
#endif
    to_hex_lower(digest, out_hex);
    return 0;
}
