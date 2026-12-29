"""Use physical display coordinates before PyAutoGUI selects legacy DPI mode."""

import ctypes


def enable_per_monitor_dpi() -> None:
    user = ctypes.windll.user32
    # Windows 10 1703+. A host may have already selected a process default.
    context = ctypes.c_void_p(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not user.SetProcessDpiAwarenessContext(context):
        user.SetThreadDpiAwarenessContext(context)
