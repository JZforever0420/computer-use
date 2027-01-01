/* Dedicated, non-interactive macOS entry point. The app is the MCP process,
   not a general-purpose Python launcher. Paths are fixed at local build time. */
#define PY_SSIZE_T_CLEAN
#include <Python.h>

static void check(PyStatus status) {
    if (PyStatus_Exception(status)) Py_ExitStatusException(status);
}

int main(int argc, char **argv) {
    if (argc != 1) {
        fputs("This app accepts only the Computer Use stdio protocol.\n", stderr);
        return 2;
    }
    PyPreConfig pre;
    PyPreConfig_InitIsolatedConfig(&pre);
    pre.utf8_mode = 1;
    check(Py_PreInitialize(&pre));
    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    config.install_signal_handlers = 1;
    char *args[] = {MCP_SCRIPT};
    check(PyConfig_SetBytesArgv(&config, 1, args));
    check(PyConfig_SetBytesString(&config, &config.program_name, VENV_PYTHON));
    check(PyConfig_SetBytesString(&config, &config.executable, VENV_PYTHON));
    check(PyConfig_SetBytesString(&config, &config.run_filename, MCP_SCRIPT));
    check(Py_InitializeFromConfig(&config));
    PyConfig_Clear(&config);
    return Py_RunMain();
}
