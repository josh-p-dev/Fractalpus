#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <bcrypt.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* CreateProcessW lpCommandLine limit is 32,767 UTF-16 code units including NUL. */
#define FP_WIN32_MAX_CMD_CHARS 32766u
#define FP_WIN32_MAX_ARG_UTF8_BYTES ((size_t)FP_WIN32_MAX_CMD_CHARS * 3u)

static int has_nul(const uint8_t *p, size_t n) {
    return (n > 0 && p != NULL && memchr(p, 0, n) != NULL) ? 1 : 0;
}

static wchar_t *utf8_to_wide(const uint8_t *s, size_t len, int64_t *out_err) {
    if (len == 0) {
        wchar_t *w = (wchar_t *)calloc(1, sizeof(wchar_t));
        if (!w && out_err) *out_err = ERROR_NOT_ENOUGH_MEMORY;
        return w;
    }
    if (!s || len > 0x3FFFFFFF) {
        if (out_err) *out_err = ERROR_INVALID_PARAMETER;
        return NULL;
    }
    int need = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)s, (int)len, NULL, 0);
    if (need <= 0) {
        if (out_err) *out_err = (int64_t)GetLastError();
        return NULL;
    }
    wchar_t *w = (wchar_t *)malloc(((size_t)need + 1) * sizeof(wchar_t));
    if (!w) {
        if (out_err) *out_err = ERROR_NOT_ENOUGH_MEMORY;
        return NULL;
    }
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)s, (int)len, w, need) != need) {
        if (out_err) *out_err = (int64_t)GetLastError();
        free(w);
        return NULL;
    }
    w[need] = L'\0';
    return w;
}

typedef struct { wchar_t *buf; size_t len; size_t cap; } WBuf;

static int wbuf_push(WBuf *b, wchar_t c, int64_t *out_err) {
    if (b->len >= FP_WIN32_MAX_CMD_CHARS) {
        if (out_err && *out_err == 0) *out_err = ERROR_INVALID_PARAMETER;
        return -1;
    }
    if (b->len + 2 > b->cap) {
        size_t max_cap = (size_t)FP_WIN32_MAX_CMD_CHARS + 1u;
        size_t nc = b->cap ? (b->cap * 2u) : 128u;
        if (nc < b->len + 2u) nc = b->len + 2u;
        if (nc > max_cap) nc = max_cap;
        wchar_t *nb = (wchar_t *)realloc(b->buf, nc * sizeof(wchar_t));
        if (!nb) {
            if (out_err && *out_err == 0) *out_err = ERROR_NOT_ENOUGH_MEMORY;
            return -1;
        }
        b->buf = nb;
        b->cap = nc;
    }
    b->buf[b->len++] = c;
    b->buf[b->len] = L'\0';
    return 0;
}

static int wbuf_append_prog(WBuf *b, const wchar_t *prog, int64_t *out_err) {
    /* Windows filenames cannot contain '"'. Always quoting argv[0] ensures
       CreateProcessW(NULL, lpCommandLine, ...) terminates executable parsing at
       the closing quote instead of extending into subsequent argv tokens. */
    if (!prog || *prog == L'\0') {
        if (out_err && *out_err == 0) *out_err = ERROR_INVALID_PARAMETER;
        return -1;
    }
    for (const wchar_t *p = prog; *p; ++p) {
        if (*p == L'"') {
            if (out_err && *out_err == 0) *out_err = ERROR_INVALID_PARAMETER;
            return -1;
        }
    }
    if (wbuf_push(b, L'"', out_err) != 0) return -1;
    for (const wchar_t *p = prog; *p; ++p) {
        if (wbuf_push(b, *p, out_err) != 0) return -1;
    }
    return wbuf_push(b, L'"', out_err);
}

static int wbuf_append_arg(WBuf *b, const wchar_t *arg, int64_t *out_err) {
    int quote = (*arg == L'\0');
    for (const wchar_t *p = arg; !quote && *p; ++p) {
        if (*p == L' ' || *p == L'\t' || *p == L'\n' || *p == L'\v' || *p == L'"') quote = 1;
    }
    if (!quote) {
        for (const wchar_t *p = arg; *p; ++p) {
            if (wbuf_push(b, *p, out_err) != 0) return -1;
        }
        return 0;
    }
    if (wbuf_push(b, L'"', out_err) != 0) return -1;
    for (const wchar_t *p = arg; ; ++p) {
        size_t bs = 0;
        while (*p == L'\\') { ++bs; ++p; }
        if (*p == L'\0') {
            for (size_t i = 0; i < bs * 2; ++i) {
                if (wbuf_push(b, L'\\', out_err) != 0) return -1;
            }
            break;
        }
        size_t emit = (*p == L'"') ? (bs * 2 + 1) : bs;
        for (size_t i = 0; i < emit; ++i) {
            if (wbuf_push(b, L'\\', out_err) != 0) return -1;
        }
        if (wbuf_push(b, *p, out_err) != 0) return -1;
    }
    return wbuf_push(b, L'"', out_err);
}

static void to_hex_lower(const uint8_t digest[32], uint8_t *out_hex) {
    static const char hex[] = "0123456789abcdef";
    for (int i = 0; i < 32; ++i) {
        out_hex[i * 2] = (uint8_t)hex[(digest[i] >> 4) & 0xF];
        out_hex[i * 2 + 1] = (uint8_t)hex[digest[i] & 0xF];
    }
}

static DWORD fp_win32_sanitize_creation_flags(DWORD flags) {
    flags &= ~(DWORD)(DETACHED_PROCESS | CREATE_NEW_CONSOLE);
    flags |= CREATE_NO_WINDOW;
    return flags;
}

static void fp_win32_init_hidden_startupinfo(STARTUPINFOW *si) {
    ZeroMemory(si, sizeof(*si));
    si->cb = sizeof(*si);
    si->dwFlags |= STARTF_USESHOWWINDOW;
    si->wShowWindow = SW_HIDE;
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
    if (!prog_ptr || prog_len == 0 || prog_len > FP_WIN32_MAX_ARG_UTF8_BYTES ||
        has_nul(prog_ptr, prog_len) ||
        (cwd_len > 0 && !cwd_ptr) || has_nul(cwd_ptr, cwd_len) ||
        (args_len > 0 && !args_ptr) || (size_t)argc > args_len) {
        *out_err = ERROR_INVALID_PARAMETER;
        return -1;
    }
    WBuf cmd = {0};
    wchar_t *wprog = utf8_to_wide(prog_ptr, prog_len, out_err);
    wchar_t *wcwd = (cwd_len > 0) ? utf8_to_wide(cwd_ptr, cwd_len, out_err) : NULL;
    if (!wprog || (cwd_len > 0 && !wcwd)) { free(wprog); free(wcwd); return -1; }
    int ok = (wbuf_append_prog(&cmd, wprog, out_err) == 0);
    size_t off = 0;
    size_t argc_sz = (size_t)argc;
    for (size_t i = 0; ok && i < argc_sz; ++i) {
        if (!args_ptr || off >= args_len) { *out_err = ERROR_INVALID_PARAMETER; ok = 0; break; }
        const uint8_t *end = (const uint8_t *)memchr(args_ptr + off, 0, args_len - off);
        if (!end) { *out_err = ERROR_INVALID_PARAMETER; ok = 0; break; }
        size_t alen = (size_t)(end - (args_ptr + off));
        if (alen > FP_WIN32_MAX_ARG_UTF8_BYTES) { *out_err = ERROR_INVALID_PARAMETER; ok = 0; break; }
        wchar_t *warg = utf8_to_wide(args_ptr + off, alen, out_err);
        off = (size_t)(end - args_ptr) + 1;
        if (!warg || wbuf_push(&cmd, L' ', out_err) != 0 || wbuf_append_arg(&cmd, warg, out_err) != 0) ok = 0;
        free(warg);
    }
    if (ok && off != args_len) {
        *out_err = ERROR_INVALID_PARAMETER;
        ok = 0;
    }
    if (!ok) {
        if (*out_err == 0) *out_err = ERROR_NOT_ENOUGH_MEMORY;
        free(wprog); free(wcwd); free(cmd.buf);
        return -1;
    }
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    fp_win32_init_hidden_startupinfo(&si);
    ZeroMemory(&pi, sizeof(pi));
    /* Request CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB | CREATE_SUSPENDED, verify
       complete detachment from any enclosing Job Object (including nested outer jobs)
       before resuming, and terminate cleanly on partial breakaway. */
    DWORD flags = fp_win32_sanitize_creation_flags(
        CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB | CREATE_SUSPENDED
    );
    BOOL spawned = CreateProcessW(NULL, cmd.buf, NULL, NULL, FALSE, flags, NULL, wcwd, &si, &pi);
    if (!spawned) {
        *out_err = (int64_t)GetLastError();
        free(wprog); free(wcwd); free(cmd.buf);
        return -1;
    }
    BOOL in_job = FALSE;
    if (!IsProcessInJob(pi.hProcess, NULL, &in_job)) {
        DWORD jerr = GetLastError();
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        free(wprog); free(wcwd); free(cmd.buf);
        *out_err = (int64_t)(jerr ? jerr : ERROR_ACCESS_DENIED);
        return -1;
    }
    if (in_job) {
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        free(wprog); free(wcwd); free(cmd.buf);
        *out_err = (int64_t)ERROR_ACCESS_DENIED;
        return -1;
    }
    if (ResumeThread(pi.hThread) == (DWORD)-1) {
        DWORD rerr = GetLastError();
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        free(wprog); free(wcwd); free(cmd.buf);
        *out_err = (int64_t)(rerr ? rerr : ERROR_ACCESS_DENIED);
        return -1;
    }
    *out_pid = (uint32_t)pi.dwProcessId;
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    free(wprog); free(wcwd); free(cmd.buf);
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
    if (!path_ptr || path_len == 0 || has_nul(path_ptr, path_len)) {
        *out_err = ERROR_INVALID_PARAMETER;
        return -1;
    }
    wchar_t *wpath = utf8_to_wide(path_ptr, path_len, out_err);
    if (!wpath) return -1;
    ULARGE_INTEGER avail;
    avail.QuadPart = 0;
    BOOL ok = GetDiskFreeSpaceExW(wpath, &avail, NULL, NULL);
    DWORD err = ok ? 0 : GetLastError();
    free(wpath);
    if (!ok) {
        *out_err = (int64_t)err;
        return -1;
    }
    *out_bytes = (uint64_t)avail.QuadPart;
    return 0;
}

static int32_t bcrypt_sha256_impl(
    const uint8_t *data, size_t data_len, HANDLE hfile,
    uint8_t *out_hex, size_t out_hex_len, int64_t *out_err
) {
    if (!out_hex || out_hex_len < 64) { *out_err = ERROR_INVALID_PARAMETER; return -1; }
    BCRYPT_ALG_HANDLE alg = NULL;
    BCRYPT_HASH_HANDLE hash = NULL;
    uint8_t digest[32];
    NTSTATUS st = BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, NULL, 0);
    if (st < 0) { *out_err = (int64_t)st; return -1; }
    st = BCryptCreateHash(alg, &hash, NULL, 0, NULL, 0, 0);
    if (st < 0) { *out_err = (int64_t)st; BCryptCloseAlgorithmProvider(alg, 0); return -1; }
    int32_t rc = 0;
    if (hfile != INVALID_HANDLE_VALUE) {
        uint8_t *buf = (uint8_t *)malloc(65536);
        if (!buf) { *out_err = ERROR_NOT_ENOUGH_MEMORY; rc = -1; }
        else {
            DWORD nread = 0;
            BOOL rok = TRUE;
            while ((rok = ReadFile(hfile, buf, 65536, &nread, NULL)) != FALSE) {
                if (nread == 0) break;
                st = BCryptHashData(hash, buf, nread, 0);
                if (st < 0) { *out_err = (int64_t)st; rc = -1; break; }
            }
            if (rc == 0 && !rok) { *out_err = (int64_t)GetLastError(); rc = -1; }
            free(buf);
        }
    } else if (data_len > 0) {
        if (!data) { *out_err = ERROR_INVALID_PARAMETER; rc = -1; }
        size_t off = 0;
        while (rc == 0 && off < data_len) {
            size_t rem = data_len - off;
            ULONG chunk = (rem > 0x40000000ULL) ? 0x40000000UL : (ULONG)rem;
            st = BCryptHashData(hash, (PUCHAR)(data + off), chunk, 0);
            if (st < 0) { *out_err = (int64_t)st; rc = -1; break; }
            off += chunk;
        }
    }
    if (rc == 0) {
        st = BCryptFinishHash(hash, digest, 32, 0);
        if (st < 0) { *out_err = (int64_t)st; rc = -1; }
        else to_hex_lower(digest, out_hex);
    }
    BCryptDestroyHash(hash);
    BCryptCloseAlgorithmProvider(alg, 0);
    return rc;
}

int32_t fp_sys_sha256_bytes(
    const uint8_t *data_ptr, size_t data_len,
    uint8_t *out_hex, size_t out_hex_len,
    int64_t *out_err, size_t out_err_len
) {
    if (!out_err || out_err_len < 1) return -1;
    *out_err = 0;
    return bcrypt_sha256_impl(data_ptr, data_len, INVALID_HANDLE_VALUE, out_hex, out_hex_len, out_err);
}

int32_t fp_sys_sha256_file(
    const uint8_t *path_ptr, size_t path_len,
    uint8_t *out_hex, size_t out_hex_len,
    int64_t *out_err, size_t out_err_len
) {
    if (!out_err || out_err_len < 1) return -1;
    *out_err = 0;
    if (!path_ptr || path_len == 0 || has_nul(path_ptr, path_len)) {
        *out_err = ERROR_INVALID_PARAMETER;
        return -1;
    }
    wchar_t *wpath = utf8_to_wide(path_ptr, path_len, out_err);
    if (!wpath) return -1;
    HANDLE hf = CreateFileW(
        wpath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, NULL
    );
    DWORD open_err = (hf == INVALID_HANDLE_VALUE) ? GetLastError() : 0;
    free(wpath);
    if (hf == INVALID_HANDLE_VALUE) {
        *out_err = (int64_t)open_err;
        return -1;
    }
    int32_t rc = bcrypt_sha256_impl(NULL, 0, hf, out_hex, out_hex_len, out_err);
    CloseHandle(hf);
    return rc;
}
