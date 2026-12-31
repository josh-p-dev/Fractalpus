#if defined(__linux__)
#define _GNU_SOURCE
#elif !defined(__APPLE__)
#define _POSIX_C_SOURCE 200809L
#endif
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#if defined(__linux__)
#include <linux/if_alg.h>
#include <sys/syscall.h>
#endif

#if defined(__APPLE__)
#include <CommonCrypto/CommonDigest.h>
#include <libproc.h>
#else
#include <dlfcn.h>
#endif

#ifdef PATH_MAX
#define FP_POSIX_MAX_PATH ((size_t)(PATH_MAX > 4096 ? PATH_MAX : 4096))
#else
#define FP_POSIX_MAX_PATH ((size_t)4096)
#endif

extern char **environ;

static int has_nul(const uint8_t *p, size_t n) {
    return (n > 0 && p != NULL && memchr(p, 0, n) != NULL) ? 1 : 0;
}

static char *dup_cstr(const uint8_t *p, size_t n) {
    if (n == SIZE_MAX || (n > 0 && !p)) return NULL;
    char *s = (char *)malloc(n + 1);
    if (!s) return NULL;
    if (n > 0) memcpy(s, p, n);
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

#if !(defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__))
/* Serializes pipe() -> fcntl(FD_CLOEXEC) + fork() on platforms without atomic pipe2(O_CLOEXEC). */
static pthread_mutex_t g_spawn_pipe_lock = PTHREAD_MUTEX_INITIALIZER;

static int set_cloexec(int fd) {
    int f = fcntl(fd, F_GETFD);
    return (f < 0) ? -1 : fcntl(fd, F_SETFD, f | FD_CLOEXEC);
}
#endif

static int make_cloexec_pipe(int p[2]) {
#if defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__)
    return pipe2(p, O_CLOEXEC);
#else
    if (pipe(p) != 0) return -1;
    if (set_cloexec(p[0]) != 0 || set_cloexec(p[1]) != 0) {
        int saved = errno;
        close(p[0]);
        close(p[1]);
        p[0] = -1;
        p[1] = -1;
        errno = saved;
        return -1;
    }
    return 0;
#endif
}

static int make_cloexec_sockpair(int sv[2]) {
#if defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__)
    return socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sv);
#else
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, sv) != 0) return -1;
    if (set_cloexec(sv[0]) != 0 || set_cloexec(sv[1]) != 0) {
        int saved = errno;
        close(sv[0]);
        close(sv[1]);
        sv[0] = -1;
        sv[1] = -1;
        errno = saved;
        return -1;
    }
#if defined(SO_NOSIGPIPE)
    int one = 1;
    if (setsockopt(sv[0], SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one)) != 0 ||
        setsockopt(sv[1], SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one)) != 0) {
        int saved = errno;
        close(sv[0]);
        close(sv[1]);
        sv[0] = -1;
        sv[1] = -1;
        errno = saved;
        return -1;
    }
#endif
    return 0;
#endif
}

static int send_byte_nosig(int fd, uint8_t b) {
    int flags = 0;
#if defined(MSG_NOSIGNAL)
    flags = MSG_NOSIGNAL;
#endif
    for (;;) {
        ssize_t w = send(fd, &b, sizeof(b), flags);
        if (w == (ssize_t)sizeof(b)) return 0;
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        errno = EIO;
        return -1;
    }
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

static int write_exact(int fd, const void *src, size_t n) {
    const uint8_t *p = (const uint8_t *)src;
    size_t sent = 0;
    while (sent < n) {
        ssize_t w = write(fd, p + sent, n - sent);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (w == 0) {
            errno = EIO;
            return -1;
        }
        sent += (size_t)w;
    }
    return 0;
}

static void report_err_and_exit(int err_fd, int err_code) {
    int code = err_code ? err_code : EIO;
    (void)write_exact(err_fd, &code, sizeof(code));
    _exit(127);
}

static int compute_max_fd_before_fork(void) {
    int best = 1024;
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0) {
        if (rl.rlim_cur != RLIM_INFINITY) {
            int cur = (rl.rlim_cur > (rlim_t)INT_MAX) ? INT_MAX : (int)rl.rlim_cur;
            if (cur > best) best = cur;
        }
        if (rl.rlim_max != RLIM_INFINITY) {
            int mx = (rl.rlim_max > (rlim_t)INT_MAX) ? INT_MAX : (int)rl.rlim_max;
            if (mx > best) best = mx;
        }
    }
    long sc = sysconf(_SC_OPEN_MAX);
    if (sc > 0) {
        int s = (sc > (long)INT_MAX) ? INT_MAX : (int)sc;
        if (s > best) best = s;
    }
    return best;
}

#if defined(__linux__) && defined(SYS_getdents64)
struct fp_linux_dirent64 {
    uint64_t d_ino;
    int64_t  d_off;
    uint16_t d_reclen;
    uint8_t  d_type;
    char     d_name[];
};

static int parse_fd_name(const char *name) {
    if (!name || name[0] < '0' || name[0] > '9') return -1;
    int val = 0;
    for (const char *p = name; *p; ++p) {
        if (*p < '0' || *p > '9') return -1;
        int digit = *p - '0';
        if (val > (INT_MAX - digit) / 10) return -1;
        val = val * 10 + digit;
    }
    return val;
}

static int close_fds_via_proc_self_fd_keep2(int keep_a, int keep_b) {
    int dir_fd = open("/proc/self/fd", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir_fd < 0) return -1;
    union {
        char bytes[4096];
        uint64_t align;
    } buf;
    const size_t name_off = offsetof(struct fp_linux_dirent64, d_name);
    for (;;) {
        int batch[128];
        size_t batch_len = 0;
        int closed_any = 0;
        for (;;) {
            long nread = syscall(SYS_getdents64, dir_fd, buf.bytes, sizeof(buf.bytes));
            if (nread < 0) {
                if (errno == EINTR) continue;
                close(dir_fd);
                return -1;
            }
            if (nread == 0) break;
            long bpos = 0;
            while (bpos < nread) {
                uint16_t reclen = 0;
                if ((size_t)(nread - bpos) < name_off + 1) break;
                memcpy(&reclen, buf.bytes + bpos + offsetof(struct fp_linux_dirent64, d_reclen), sizeof(reclen));
                if (reclen < name_off + 1 || bpos + (long)reclen > nread) break;
                const char *dname = buf.bytes + bpos + name_off;
                int fd = parse_fd_name(dname);
                if (fd > STDERR_FILENO && fd != keep_a && fd != keep_b && fd != dir_fd) {
                    if (batch_len == sizeof(batch) / sizeof(batch[0])) {
                        for (size_t i = 0; i < batch_len; ++i) {
                            if (close(batch[i]) == 0) closed_any = 1;
                        }
                        batch_len = 0;
                    }
                    batch[batch_len++] = fd;
                }
                bpos += (long)reclen;
            }
        }
        for (size_t i = 0; i < batch_len; ++i) {
            if (close(batch[i]) == 0) closed_any = 1;
        }
        if (!closed_any) break;
        if (lseek(dir_fd, 0, SEEK_SET) < 0) {
            close(dir_fd);
            return -1;
        }
    }
    close(dir_fd);
    return 0;
}
#endif

static void close_unrelated_fds_keep2(int keep_a, int keep_b, int max_fd) {
    int lo = (keep_a < keep_b) ? keep_a : keep_b;
    int hi = (keep_a < keep_b) ? keep_b : keep_a;
#if defined(__linux__) && defined(SYS_close_range)
    int ok = 1;
    if (lo > STDERR_FILENO + 1) {
        if (syscall(SYS_close_range, (unsigned)(STDERR_FILENO + 1), (unsigned)(lo - 1), 0) != 0) {
            ok = 0;
        }
    }
    if (ok && hi > lo + 1) {
        if (syscall(SYS_close_range, (unsigned)(lo + 1), (unsigned)(hi - 1), 0) != 0) {
            ok = 0;
        }
    }
    if (ok && hi < INT_MAX) {
        if (syscall(SYS_close_range, (unsigned)(hi + 1), ~0U, 0) != 0) {
            ok = 0;
        }
    }
    if (ok) return;
#endif
#if defined(__linux__) && defined(SYS_getdents64)
    if (close_fds_via_proc_self_fd_keep2(keep_a, keep_b) == 0) return;
#endif
#if defined(__APPLE__)
    {
        struct proc_fdinfo fds[256];
        pid_t self_pid = getpid();
        int proc_ok = 1;
        for (;;) {
            int bytes = proc_pidinfo(self_pid, PROC_PIDLISTFDS, 0, fds, (int)sizeof(fds));
            if (bytes <= 0) {
                proc_ok = 0;
                break;
            }
            int count = bytes / (int)sizeof(struct proc_fdinfo);
            int closed_any = 0;
            for (int i = 0; i < count; ++i) {
                int fd = fds[i].proc_fd;
                if (fd > STDERR_FILENO && fd != keep_a && fd != keep_b) {
                    if (close(fd) == 0) closed_any = 1;
                }
            }
            if (!closed_any) {
                if (count >= (int)(sizeof(fds) / sizeof(fds[0]))) {
                    proc_ok = 0;
                }
                break;
            }
        }
        if (proc_ok) return;
    }
#endif
    for (int fd = STDERR_FILENO + 1; fd < max_fd; ++fd) {
        if (fd != keep_a && fd != keep_b) close(fd);
    }
}

static void free_str_list(char **list, size_t count) {
    if (!list) return;
    for (size_t i = 0; i < count; ++i) free(list[i]);
    free(list);
}

/* Pre-allocate PATH snapshot + single bounded reusable exec buffer before fork()
   so the grandchild uses O(|PATH| + min(prog_len, PATH_MAX)) memory and only calls
   async-signal-safe functions after fork(). */
static int prepare_exec_path(
    const uint8_t *prog_ptr, size_t prog_len,
    char **out_path_copy, char **out_exec_buf, size_t *out_exec_cap, int64_t *out_err
) {
    *out_path_copy = NULL;
    *out_exec_buf = NULL;
    *out_exec_cap = 0;
    if (memchr(prog_ptr, '/', prog_len) != NULL) {
        return 0;
    }
    if (prog_len > FP_POSIX_MAX_PATH) {
        *out_err = ENAMETOOLONG;
        return -1;
    }
    const char *path_env = getenv("PATH");
    if (!path_env) path_env = "/usr/bin:/bin";
    size_t path_len = strlen(path_env);
    char *path_copy = dup_cstr((const uint8_t *)path_env, path_len);
    if (!path_copy) {
        *out_err = ENOMEM;
        return -1;
    }
    size_t cap = FP_POSIX_MAX_PATH + 1;
    char *exec_buf = (char *)malloc(cap);
    if (!exec_buf) {
        free(path_copy);
        *out_err = ENOMEM;
        return -1;
    }
    *out_path_copy = path_copy;
    *out_exec_buf = exec_buf;
    *out_exec_cap = cap;
    return 0;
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
    if (!prog_ptr || prog_len == 0 || has_nul(prog_ptr, prog_len) ||
        (cwd_len > 0 && !cwd_ptr) || has_nul(cwd_ptr, cwd_len) ||
        (args_len > 0 && !args_ptr) || (size_t)argc > args_len) {
        *out_err = EINVAL;
        return -1;
    }
    size_t argc_sz = (size_t)argc;
    if (argc_sz > (SIZE_MAX / sizeof(char *)) - 2) {
        *out_err = ENOMEM;
        return -1;
    }
    char **argv = (char **)calloc(argc_sz + 2, sizeof(char *));
    char *cwd = (cwd_len > 0) ? dup_cstr(cwd_ptr, cwd_len) : NULL;
    if (!argv || (cwd_len > 0 && !cwd)) {
        *out_err = ENOMEM;
        free(argv);
        free(cwd);
        return -1;
    }
    size_t argv_count = 0;
    argv[0] = dup_cstr(prog_ptr, prog_len);
    int ok = (argv[0] != NULL);
    if (ok) argv_count = 1;
    size_t off = 0;
    for (size_t i = 0; ok && i < argc_sz; ++i) {
        if (!args_ptr || off >= args_len) { *out_err = EINVAL; ok = 0; break; }
        const uint8_t *end = (const uint8_t *)memchr(args_ptr + off, 0, args_len - off);
        if (!end) { *out_err = EINVAL; ok = 0; break; }
        size_t alen = (size_t)(end - (args_ptr + off));
        argv[i + 1] = dup_cstr(args_ptr + off, alen);
        off = (size_t)(end - args_ptr) + 1;
        if (!argv[i + 1]) { *out_err = ENOMEM; ok = 0; break; }
        argv_count = i + 2;
    }
    if (ok && off != args_len) {
        *out_err = EINVAL;
        ok = 0;
    }
    char *path_copy = NULL;
    char *exec_buf = NULL;
    size_t exec_buf_cap = 0;
    if (ok && prepare_exec_path(prog_ptr, prog_len, &path_copy, &exec_buf, &exec_buf_cap, out_err) != 0) {
        ok = 0;
    }
    if (!ok) {
        if (*out_err == 0) *out_err = ENOMEM;
        free_str_list(argv, argv_count);
        free(path_copy);
        free(exec_buf);
        free(cwd);
        return -1;
    }
    int max_fd = compute_max_fd_before_fork();
    int pid_pipe[2] = {-1, -1};
    int err_pipe[2] = {-1, -1};
    int go_sock[2] = {-1, -1};
#if !(defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__))
    pthread_mutex_lock(&g_spawn_pipe_lock);
#endif
    if (make_cloexec_pipe(pid_pipe) != 0 ||
        make_cloexec_pipe(err_pipe) != 0 ||
        make_cloexec_sockpair(go_sock) != 0) {
        int saved = errno;
#if !(defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__))
        pthread_mutex_unlock(&g_spawn_pipe_lock);
#endif
        *out_err = saved ? saved : ENOMEM;
        free_str_list(argv, argv_count);
        free(path_copy);
        free(exec_buf);
        free(cwd);
        for (int i = 0; i < 2; ++i) {
            if (pid_pipe[i] >= 0) close(pid_pipe[i]);
            if (err_pipe[i] >= 0) close(err_pipe[i]);
            if (go_sock[i] >= 0) close(go_sock[i]);
        }
        return -1;
    }
    pid_t mid = fork();
#if !(defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__))
    if (mid != 0) {
        int fork_err = errno;
        pthread_mutex_unlock(&g_spawn_pipe_lock);
        errno = fork_err;
    }
#endif
    if (mid < 0) {
        *out_err = errno;
        free_str_list(argv, argv_count);
        free(path_copy);
        free(exec_buf);
        free(cwd);
        close(pid_pipe[0]); close(pid_pipe[1]);
        close(err_pipe[0]); close(err_pipe[1]);
        close(go_sock[0]); close(go_sock[1]);
        return -1;
    }
    if (mid == 0) {
        close(pid_pipe[0]);
        close(err_pipe[0]);
        close(go_sock[1]);
        if (setsid() < 0) {
            close(go_sock[0]);
            report_err_and_exit(err_pipe[1], errno);
        }
        if (cwd && chdir(cwd) != 0) {
            close(go_sock[0]);
            report_err_and_exit(err_pipe[1], errno);
        }
        pid_t grand = fork();
        if (grand < 0) {
            int e = errno;
            close(go_sock[0]);
            report_err_and_exit(err_pipe[1], e);
        }
        if (grand > 0) {
            close(go_sock[0]);
            if ((uint64_t)grand > UINT32_MAX) {
                report_err_and_exit(err_pipe[1], EOVERFLOW);
            }
            uint32_t gpid = (uint32_t)grand;
            if (write_exact(pid_pipe[1], &gpid, sizeof(gpid)) != 0) {
                report_err_and_exit(err_pipe[1], errno ? errno : EIO);
            }
            _exit(0);
        }
        close(pid_pipe[1]);
        int err_fd = err_pipe[1];
        int go_fd = go_sock[0];
        if (err_fd <= STDERR_FILENO) {
            int moved = fcntl(err_fd, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
            if (moved < 0) {
                int e = errno;
                close(go_fd);
                report_err_and_exit(err_fd, e);
            }
            close(err_fd);
            err_fd = moved;
        }
        if (go_fd <= STDERR_FILENO) {
            int moved = fcntl(go_fd, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
            if (moved < 0) {
                int e = errno;
                close(go_fd);
                report_err_and_exit(err_fd, e);
            }
            close(go_fd);
            go_fd = moved;
        }
        int devnull = open("/dev/null", O_RDWR | O_CLOEXEC);
        if (devnull < 0) {
            int e = errno;
            close(go_fd);
            report_err_and_exit(err_fd, e);
        }
        /* Ensure devnull > STDERR_FILENO so dup2(devnull, 0/1/2) is never a no-op
           that preserves O_CLOEXEC when standard streams were initially closed. */
        if (devnull <= STDERR_FILENO) {
            int moved = fcntl(devnull, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
            if (moved < 0) {
                int e = errno;
                close(devnull);
                close(go_fd);
                report_err_and_exit(err_fd, e);
            }
            close(devnull);
            devnull = moved;
        }
        if (dup2(devnull, STDIN_FILENO) < 0 ||
            dup2(devnull, STDOUT_FILENO) < 0 ||
            dup2(devnull, STDERR_FILENO) < 0) {
            int e = errno;
            close(devnull);
            close(go_fd);
            report_err_and_exit(err_fd, e);
        }
        close(devnull);
        /* Close ALL unrelated descriptors (including any concurrent thread's go_sock[1])
           BEFORE blocking on go_fd so overlapping forks can never form a writer cycle. */
        close_unrelated_fds_keep2(err_fd, go_fd, max_fd);
        /* Wait for parent to accept mid's status + PID and send 'G' on go_sock,
           then send grandchild-only 'A' ACK back so a concurrent fork that briefly
           inherited go_sock[0] cannot mask premature grandchild death. */
        uint8_t go = 0;
        ssize_t rn_go = read_exact(go_fd, &go, sizeof(go));
        int go_err = (rn_go < 0) ? errno : 0;
        if (rn_go != (ssize_t)sizeof(go) || go != 'G') {
            close(go_fd);
            report_err_and_exit(err_fd, go_err ? go_err : ECHILD);
        }
        if (send_byte_nosig(go_fd, 'A') != 0) {
            int e = errno ? errno : EIO;
            close(go_fd);
            report_err_and_exit(err_fd, e);
        }
        close(go_fd);
        /* Direct execve without implicit /bin/sh fallback: executable text files
           lacking a #! shebang fail explicitly with ENOEXEC. */
        if (!path_copy) {
            execve(argv[0], argv, environ);
            report_err_and_exit(err_fd, errno);
        }
        int last_err = ENOENT;
        int saw_eacces = 0;
        int saw_enametoolong = 0;
        const char *p = path_copy;
        for (;;) {
            const char *colon = strchr(p, ':');
            size_t dlen = colon ? (size_t)(colon - p) : strlen(p);
            const char *dir = (dlen == 0) ? "." : p;
            size_t eff_dlen = (dlen == 0) ? 1 : dlen;
            int need_slash = (dir[eff_dlen - 1] != '/');
            if (eff_dlen >= exec_buf_cap ||
                (size_t)need_slash >= exec_buf_cap - eff_dlen ||
                prog_len >= exec_buf_cap - eff_dlen - (size_t)need_slash) {
                saw_enametoolong = 1;
            } else {
                memcpy(exec_buf, dir, eff_dlen);
                size_t pos = eff_dlen;
                if (need_slash) exec_buf[pos++] = '/';
                memcpy(exec_buf + pos, argv[0], prog_len);
                exec_buf[pos + prog_len] = '\0';
                execve(exec_buf, argv, environ);
                int e = errno;
                last_err = e;
                if (e == EACCES) {
                    saw_eacces = 1;
                } else if (e != ENOENT && e != ENOTDIR) {
                    report_err_and_exit(err_fd, e);
                }
            }
            if (!colon) break;
            p = colon + 1;
        }
        if (saw_eacces) {
            report_err_and_exit(err_fd, EACCES);
        }
        if (saw_enametoolong && last_err == ENOENT) {
            report_err_and_exit(err_fd, ENAMETOOLONG);
        }
        report_err_and_exit(err_fd, last_err);
    }
    close(pid_pipe[1]);
    close(err_pipe[1]);
    close(go_sock[0]);
    int st = 0;
    pid_t wrc = -1;
    do {
        wrc = waitpid(mid, &st, 0);
    } while (wrc < 0 && errno == EINTR);
    int wait_errno = (wrc < 0) ? errno : 0;
    uint32_t gpid = 0;
    ssize_t rn_pid = read_exact(pid_pipe[0], &gpid, sizeof(gpid));
    int pid_read_errno = (rn_pid < 0) ? errno : 0;
    close(pid_pipe[0]);

    int mid_ok = 1;
    int pre_err = 0;
    if (wrc < 0) {
        /* ECHILD means the intermediate child was already reaped (SIGCHLD=SIG_IGN,
           SA_NOCLDWAIT, or a competing thread/handler). Valid gpid + clean err_pipe
           EOF after parent-authorized release prove the grandchild launched cleanly. */
        if (wait_errno != ECHILD) {
            mid_ok = 0;
            pre_err = wait_errno ? wait_errno : ECHILD;
        }
    } else if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        mid_ok = 0;
        pre_err = ECHILD;
    }
    if (mid_ok && (rn_pid != (ssize_t)sizeof(gpid) || gpid == 0)) {
        mid_ok = 0;
        pre_err = (rn_pid < 0 && pid_read_errno) ? pid_read_errno : ECHILD;
    }

    if (mid_ok) {
        if (send_byte_nosig(go_sock[1], 'G') != 0) {
            mid_ok = 0;
            pre_err = errno ? errno : EIO;
        } else {
            uint8_t ack = 0;
            ssize_t rn_ack = read_exact(go_sock[1], &ack, sizeof(ack));
            int ack_err = (rn_ack < 0) ? errno : 0;
            if (rn_ack != (ssize_t)sizeof(ack) || ack != 'A') {
                mid_ok = 0;
                /* Linux af_unix.c sets ECONNRESET when the last peer closes with 'G'
                   unread; normalize ACK-side ECONNRESET to EPIPE. */
                pre_err = (rn_ack < 0 && ack_err && ack_err != ECONNRESET) ? ack_err : EPIPE;
            }
        }
    }
    close(go_sock[1]);

    int child_err = 0;
    ssize_t rn_err = read_exact(err_pipe[0], &child_err, sizeof(child_err));
    int err_read_errno = (rn_err < 0) ? errno : 0;
    close(err_pipe[0]);
    free_str_list(argv, argv_count);
    free(path_copy);
    free(exec_buf);
    free(cwd);
    if (rn_err == (ssize_t)sizeof(child_err)) {
        *out_err = child_err ? child_err : (pre_err ? pre_err : EIO);
        return -1;
    }
    if (rn_err != 0) {
        *out_err = (rn_err < 0 && err_read_errno) ? err_read_errno : (pre_err ? pre_err : EIO);
        return -1;
    }
    if (!mid_ok) {
        *out_err = pre_err ? pre_err : ECHILD;
        return -1;
    }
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
    uint64_t bavail = (uint64_t)st.f_bavail;
    if (unit != 0 && bavail > UINT64_MAX / unit) {
        *out_err = EOVERFLOW;
        return -1;
    }
    *out_bytes = bavail * unit;
    return 0;
}

#if !defined(__APPLE__)
typedef struct evp_md_ctx_st fp_evp_md_ctx;
typedef struct evp_md_st fp_evp_md;
typedef struct engine_st fp_evp_engine;

typedef fp_evp_md_ctx *(*fp_evp_md_ctx_new_fn)(void);
typedef void (*fp_evp_md_ctx_free_fn)(fp_evp_md_ctx *);
typedef const fp_evp_md *(*fp_evp_sha256_fn)(void);
typedef int (*fp_evp_digest_init_ex_fn)(fp_evp_md_ctx *, const fp_evp_md *, fp_evp_engine *);
typedef int (*fp_evp_digest_update_fn)(fp_evp_md_ctx *, const void *, size_t);
typedef int (*fp_evp_digest_final_ex_fn)(fp_evp_md_ctx *, unsigned char *, unsigned int *);

typedef struct {
    int ready;
    fp_evp_md_ctx_new_fn ctx_new;
    fp_evp_md_ctx_free_fn ctx_free;
    fp_evp_sha256_fn sha256;
    fp_evp_digest_init_ex_fn init_ex;
    fp_evp_digest_update_fn update;
    fp_evp_digest_final_ex_fn final_ex;
} FpEvpApi;

static pthread_once_t g_evp_once = PTHREAD_ONCE_INIT;
static FpEvpApi g_evp = {0};

static int load_dlsym_fn(void *handle, const char *name, void *dst, size_t dst_sz) {
    void *sym = dlsym(handle, name);
    if (!sym || dst_sz != sizeof(sym)) return 0;
    memcpy(dst, &sym, sizeof(sym));
    return 1;
}

static void init_evp_once(void) {
    static const char *const libs[] = {
        "libcrypto.so.3",
        "libcrypto.so.1.1",
        "libcrypto.so"
    };
    for (size_t i = 0; i < sizeof(libs) / sizeof(libs[0]); ++i) {
        void *h = dlopen(libs[i], RTLD_LAZY | RTLD_LOCAL);
        if (!h) continue;
        FpEvpApi api;
        memset(&api, 0, sizeof(api));
        if (load_dlsym_fn(h, "EVP_MD_CTX_new", &api.ctx_new, sizeof(api.ctx_new)) &&
            load_dlsym_fn(h, "EVP_MD_CTX_free", &api.ctx_free, sizeof(api.ctx_free)) &&
            load_dlsym_fn(h, "EVP_sha256", &api.sha256, sizeof(api.sha256)) &&
            load_dlsym_fn(h, "EVP_DigestInit_ex", &api.init_ex, sizeof(api.init_ex)) &&
            load_dlsym_fn(h, "EVP_DigestUpdate", &api.update, sizeof(api.update)) &&
            load_dlsym_fn(h, "EVP_DigestFinal_ex", &api.final_ex, sizeof(api.final_ex))) {
            api.ready = 1;
            g_evp = api;
            return;
        }
        dlclose(h);
    }
}

static const FpEvpApi *get_evp_api(void) {
    pthread_once(&g_evp_once, init_evp_once);
    return g_evp.ready ? &g_evp : NULL;
}

#if defined(__linux__) && defined(AF_ALG)
static int af_alg_sha256_open(int *out_tfm, int *out_op, int *out_err) {
    *out_tfm = -1;
    *out_op = -1;
    int tfm = socket(AF_ALG, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    if (tfm < 0) {
        *out_err = errno ? errno : ENOSYS;
        return -1;
    }
    struct sockaddr_alg sa;
    memset(&sa, 0, sizeof(sa));
    sa.salg_family = AF_ALG;
    memcpy(sa.salg_type, "hash", 5);
    memcpy(sa.salg_name, "sha256", 7);
    if (bind(tfm, (const struct sockaddr *)&sa, sizeof(sa)) != 0) {
        *out_err = errno ? errno : ENOSYS;
        close(tfm);
        return -1;
    }
    int op = accept4(tfm, NULL, NULL, SOCK_CLOEXEC);
    if (op < 0) {
        *out_err = errno ? errno : ENOSYS;
        close(tfm);
        return -1;
    }
    *out_tfm = tfm;
    *out_op = op;
    return 0;
}

static int af_alg_send_all(int op, const uint8_t *buf, size_t len, int *out_err) {
    size_t off = 0;
    while (off < len) {
        size_t chunk = len - off;
        if (chunk > 65536u) chunk = 65536u;
        ssize_t w = send(op, buf + off, chunk, MSG_MORE | MSG_NOSIGNAL);
        if (w < 0) {
            *out_err = errno ? errno : EIO;
            return -1;
        }
        if ((size_t)w != chunk) {
            /* Linux algif_hash.c resets ctx->more (discarding accumulated hash
               state) before returning a short positive count; never resume. */
            *out_err = EIO;
            return -1;
        }
        off += chunk;
    }
    return 0;
}

static int af_alg_finish(int op, uint8_t digest[32], int *out_err) {
    ssize_t r = read_exact(op, digest, 32);
    if (r != 32) {
        *out_err = (r < 0 && errno) ? errno : EIO;
        return -1;
    }
    return 0;
}
#endif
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
    const FpEvpApi *evp = get_evp_api();
    if (evp) {
        fp_evp_md_ctx *ctx = evp->ctx_new();
        const fp_evp_md *md = evp->sha256();
        if (!ctx || !md) {
            if (ctx) evp->ctx_free(ctx);
            *out_err = ENOMEM;
            return -1;
        }
        unsigned int dlen = 0;
        int ok = (evp->init_ex(ctx, md, NULL) == 1);
        if (ok && data_len > 0) ok = (evp->update(ctx, data_ptr, data_len) == 1);
        if (ok) ok = (evp->final_ex(ctx, digest, &dlen) == 1 && dlen == 32u);
        evp->ctx_free(ctx);
        if (!ok) {
            *out_err = EIO;
            return -1;
        }
    } else {
#if defined(__linux__) && defined(AF_ALG)
        int tfm = -1;
        int op = -1;
        int aerr = 0;
        if (af_alg_sha256_open(&tfm, &op, &aerr) != 0) {
            *out_err = aerr;
            return -1;
        }
        int ok = (data_len == 0 || af_alg_send_all(op, data_ptr, data_len, &aerr) == 0) &&
                 (af_alg_finish(op, digest, &aerr) == 0);
        close(op);
        close(tfm);
        if (!ok) {
            *out_err = aerr ? aerr : EIO;
            return -1;
        }
#else
        *out_err = ENOSYS;
        return -1;
#endif
    }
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
    int fd = open(cpath, O_RDONLY | O_CLOEXEC);
    int saved = errno;
    free(cpath);
    if (fd < 0) { *out_err = saved; return -1; }
    uint8_t *buf = (uint8_t *)malloc(65536);
    if (!buf) { close(fd); *out_err = ENOMEM; return -1; }
    uint8_t digest[32];
#if defined(__APPLE__)
    CC_SHA256_CTX ctx;
    CC_SHA256_Init(&ctx);
    ssize_t n = 0;
    int rerr = 0;
    for (;;) {
        n = read(fd, buf, 65536);
        if (n > 0) {
            CC_SHA256_Update(&ctx, buf, (CC_LONG)n);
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
    CC_SHA256_Final(digest, &ctx);
#else
    const FpEvpApi *evp = get_evp_api();
    if (evp) {
        fp_evp_md_ctx *ctx = evp->ctx_new();
        const fp_evp_md *md = evp->sha256();
        if (!ctx || !md || evp->init_ex(ctx, md, NULL) != 1) {
            if (ctx) evp->ctx_free(ctx);
            free(buf);
            close(fd);
            *out_err = (!ctx || !md) ? ENOMEM : EIO;
            return -1;
        }
        int rerr = 0;
        for (;;) {
            ssize_t n = read(fd, buf, 65536);
            if (n > 0) {
                if (evp->update(ctx, buf, (size_t)n) != 1) {
                    rerr = EIO;
                    break;
                }
                continue;
            }
            if (n == 0) break;
            if (errno == EINTR) continue;
            rerr = errno;
            break;
        }
        free(buf);
        close(fd);
        if (rerr != 0) {
            evp->ctx_free(ctx);
            *out_err = rerr;
            return -1;
        }
        unsigned int dlen = 0;
        int ok = (evp->final_ex(ctx, digest, &dlen) == 1 && dlen == 32u);
        evp->ctx_free(ctx);
        if (!ok) {
            *out_err = EIO;
            return -1;
        }
    } else {
#if defined(__linux__) && defined(AF_ALG)
        int tfm = -1;
        int op = -1;
        int aerr = 0;
        if (af_alg_sha256_open(&tfm, &op, &aerr) != 0) {
            free(buf);
            close(fd);
            *out_err = aerr;
            return -1;
        }
        int rerr = 0;
        for (;;) {
            ssize_t n = read(fd, buf, 65536);
            if (n > 0) {
                if (af_alg_send_all(op, buf, (size_t)n, &rerr) != 0) break;
                continue;
            }
            if (n == 0) break;
            if (errno == EINTR) continue;
            rerr = errno;
            break;
        }
        free(buf);
        close(fd);
        if (rerr == 0 && af_alg_finish(op, digest, &aerr) != 0) {
            rerr = aerr ? aerr : EIO;
        }
        close(op);
        close(tfm);
        if (rerr != 0) {
            *out_err = rerr;
            return -1;
        }
#else
        free(buf);
        close(fd);
        *out_err = ENOSYS;
        return -1;
#endif
    }
#endif
    to_hex_lower(digest, out_hex);
    return 0;
}

int32_t fp_sys_run_silent(
    const uint8_t *prog_ptr, size_t prog_len,
    const uint8_t *args_ptr, size_t args_len, uint32_t argc,
    const uint8_t *cwd_ptr, size_t cwd_len,
    const uint8_t *stdin_ptr, size_t stdin_len,
    uint64_t timeout_ms,
    uint8_t *out_stdout, size_t out_stdout_cap,
    uint64_t *out_stdout_len, size_t out_stdout_len_cap,
    uint8_t *out_stderr, size_t out_stderr_cap,
    uint64_t *out_stderr_len, size_t out_stderr_len_cap,
    int32_t *out_exit_code, size_t out_exit_code_len,
    uint32_t *out_timed_out, size_t out_timed_out_len,
    int64_t *out_err, size_t out_err_len
) {
    (void)prog_ptr; (void)prog_len;
    (void)args_ptr; (void)args_len; (void)argc;
    (void)cwd_ptr; (void)cwd_len;
    (void)stdin_ptr; (void)stdin_len;
    (void)timeout_ms;
    (void)out_stdout; (void)out_stdout_cap;
    (void)out_stderr; (void)out_stderr_cap;
    if (out_stdout_len && out_stdout_len_cap >= 1) *out_stdout_len = 0;
    if (out_stderr_len && out_stderr_len_cap >= 1) *out_stderr_len = 0;
    if (out_exit_code && out_exit_code_len >= 1) *out_exit_code = -1;
    if (out_timed_out && out_timed_out_len >= 1) *out_timed_out = 0;
    if (out_err && out_err_len >= 1) *out_err = ENOSYS;
    return -1;
}

int32_t fp_sys_set_background_priority(int64_t *out_err, size_t out_err_len) {
    if (!out_err || out_err_len < 1) return -1;
    *out_err = 0;
    if (setpriority(PRIO_PROCESS, 0, 10) != 0) {
        int saved = errno;
        if (saved == EACCES || saved == EPERM) {
            /* Safe no-op fallback when unprivileged/restricted. */
            return 0;
        }
        *out_err = (int64_t)saved;
        return -1;
    }
    return 0;
}
