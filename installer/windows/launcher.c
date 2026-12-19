/* SPDX-License-Identifier: GPL-3.0-only
 * Keep Windows Unicode arguments and stdio intact, including MCP JSON lines. */
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

#ifdef MCP
#define MODULE L"project_mcp"
#else
#define MODULE L"experience_core.cli"
#endif

typedef int (*PythonMain)(int, wchar_t **);

int wmain(int argc, wchar_t **argv) {
    wchar_t path[32768];
    DWORD length = GetModuleFileNameW(NULL, path, ARRAYSIZE(path));
    if (!length || length >= ARRAYSIZE(path) - 32) return 1;
    wchar_t *name = wcsrchr(path, L'\\');
    if (!name) return 1;
    wcscpy(name, L"\\runtime\\python312.dll");
    HMODULE python = LoadLibraryExW(path, NULL,
        LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    PythonMain run = python ? (PythonMain)(void *)GetProcAddress(python, "Py_Main") : NULL;
    if (!run) {
        fwprintf(stderr, L"Unable to load %ls (Windows error %lu)\n", path, GetLastError());
        return 1;
    }
    wcscpy(name, L"\\runtime\\python.exe");
    wchar_t *prefix[] = {path, L"-I", L"-B", L"-X", L"utf8", L"-m", MODULE};
    size_t count = ARRAYSIZE(prefix) + argc - 1;
    wchar_t **args = calloc(count + 1, sizeof(*args));
    if (!args) return 1;
    memcpy(args, prefix, sizeof(prefix));
    memcpy(args + ARRAYSIZE(prefix), argv + 1, (argc - 1) * sizeof(*args));
    int result = run((int)count, args);
    free(args);
    return result;
}
