/*
 * nativew_trampoline.c — Thin (<100 KB) Win32 GUI-subsystem trampoline.
 *
 * Locates sibling `fractalpus-native.exe` in the same directory as this binary,
 * forwards the original command-line arguments verbatim (skipping argv[0]),
 * spawns it with CREATE_NO_WINDOW while preserving valid redirected stdio
 * handles, waits for completion, and returns the exact child exit code.
 *
 * Zero third-party dependencies (Win32 kernel32 only).
 */

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include <windows.h>

#define TRAMPOLINE_MAX_PATH 32768
#define TRAMPOLINE_MAX_CMDLINE 32768

static const wchar_t *skip_argv0(const wchar_t *cmdline) {
    const wchar_t *p = cmdline;
    if (!p) {
        return L"";
    }
    while (*p == L' ' || *p == L'\t') {
        ++p;
    }
    if (*p == L'"') {
        ++p;
        while (*p && *p != L'"') {
            ++p;
        }
        if (*p == L'"') {
            ++p;
        }
    } else {
        while (*p && *p != L' ' && *p != L'\t') {
            ++p;
        }
    }
    while (*p == L' ' || *p == L'\t') {
        ++p;
    }
    return p;
}

static int is_valid_handle(HANDLE h) {
    return (h != NULL && h != INVALID_HANDLE_VALUE);
}

static size_t wlen(const wchar_t *s) {
    size_t n = 0;
    while (s && s[n] != L'\0') {
        ++n;
    }
    return n;
}

static void wcopy(wchar_t *dst, size_t dst_cap, const wchar_t *src, size_t src_len) {
    size_t i = 0;
    if (dst_cap == 0) {
        return;
    }
    while (i < src_len && i + 1 < dst_cap) {
        dst[i] = src[i];
        ++i;
    }
    dst[i] = L'\0';
}

static int wappend(wchar_t *dst, size_t dst_cap, const wchar_t *src) {
    size_t cur = wlen(dst);
    size_t add = wlen(src);
    if (cur + add + 1 > dst_cap) {
        return 0;
    }
    for (size_t i = 0; i < add; ++i) {
        dst[cur + i] = src[i];
    }
    dst[cur + add] = L'\0';
    return 1;
}

int WINAPI wWinMain(
    HINSTANCE hInstance,
    HINSTANCE hPrevInstance,
    PWSTR lpCmdLine,
    int nCmdShow
) {
    (void)hInstance;
    (void)hPrevInstance;
    (void)lpCmdLine;
    (void)nCmdShow;

    static wchar_t self_path[TRAMPOLINE_MAX_PATH];
    static wchar_t target_path[TRAMPOLINE_MAX_PATH];
    static wchar_t child_cmdline[TRAMPOLINE_MAX_CMDLINE];

    DWORD self_len = GetModuleFileNameW(NULL, self_path, TRAMPOLINE_MAX_PATH);
    if (self_len == 0 || self_len >= TRAMPOLINE_MAX_PATH) {
        return 127;
    }

    DWORD sep_idx = self_len;
    while (sep_idx > 0 && self_path[sep_idx - 1] != L'\\' && self_path[sep_idx - 1] != L'/') {
        --sep_idx;
    }
    if (sep_idx == 0) {
        return 127;
    }

    const wchar_t *sibling_name = L"fractalpus-native.exe";
    size_t sibling_len = wlen(sibling_name);
    if ((size_t)sep_idx + sibling_len + 1 > TRAMPOLINE_MAX_PATH) {
        return 127;
    }

    wcopy(target_path, TRAMPOLINE_MAX_PATH, self_path, (size_t)sep_idx);
    if (!wappend(target_path, TRAMPOLINE_MAX_PATH, sibling_name)) {
        return 127;
    }

    DWORD attrs = GetFileAttributesW(target_path);
    if (attrs == INVALID_FILE_ATTRIBUTES || (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0) {
        return 127;
    }

    const wchar_t *args = skip_argv0(GetCommandLineW());
    child_cmdline[0] = L'\0';
    if (!wappend(child_cmdline, TRAMPOLINE_MAX_CMDLINE, L"\"") ||
        !wappend(child_cmdline, TRAMPOLINE_MAX_CMDLINE, target_path) ||
        !wappend(child_cmdline, TRAMPOLINE_MAX_CMDLINE, L"\"")) {
        return 126;
    }
    if (args && args[0] != L'\0') {
        if (!wappend(child_cmdline, TRAMPOLINE_MAX_CMDLINE, L" ") ||
            !wappend(child_cmdline, TRAMPOLINE_MAX_CMDLINE, args)) {
            return 126;
        }
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);

    HANDLE h_in = GetStdHandle(STD_INPUT_HANDLE);
    HANDLE h_out = GetStdHandle(STD_OUTPUT_HANDLE);
    HANDLE h_err = GetStdHandle(STD_ERROR_HANDLE);
    BOOL inherit_handles = FALSE;

    if (is_valid_handle(h_in) || is_valid_handle(h_out) || is_valid_handle(h_err)) {
        si.dwFlags |= STARTF_USESTDHANDLES;
        si.hStdInput = is_valid_handle(h_in) ? h_in : NULL;
        si.hStdOutput = is_valid_handle(h_out) ? h_out : NULL;
        si.hStdError = is_valid_handle(h_err) ? h_err : NULL;
        inherit_handles = TRUE;
    }

    BOOL ok = CreateProcessW(
        target_path,
        child_cmdline,
        NULL,
        NULL,
        inherit_handles,
        CREATE_NO_WINDOW,
        NULL,
        NULL,
        &si,
        &pi
    );
    if (!ok) {
        DWORD err = GetLastError();
        return err ? (int)err : 126;
    }

    WaitForSingleObject(pi.hProcess, INFINITE);

    DWORD exit_code = 1;
    if (!GetExitCodeProcess(pi.hProcess, &exit_code)) {
        exit_code = 1;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return (int)exit_code;
}
