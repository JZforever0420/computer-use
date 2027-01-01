"""Launch one installed GUI application by exact ID, without accepting commands or files."""

from __future__ import annotations

import re
import time
from pathlib import Path

from ..execution import TargetUnavailable

# Messaging sessions are switch-only, as in the Windows connector.
_SWITCH_ONLY = {"com.tencent.xinwechat", "com.tencent.wechat", "com.tencent.wechatmac"}


def _installed_url(workspace, bundle_id):
    from Foundation import NSBundle

    if not hasattr(workspace, "URLsForApplicationsWithBundleIdentifier_"):
        raise TargetUnavailable("This macOS version cannot verify a unique installation.")
    roots = (Path("/System/Applications"), Path("/Applications"), Path.home() / "Applications")
    matches = {}
    for url in workspace.URLsForApplicationsWithBundleIdentifier_(bundle_id) or ():
        if not url.isFileURL():
            continue
        path = Path(url.path())
        if (
            path.suffix != ".app" or not path.is_absolute() or path.resolve() != path
            or not any(root in path.parents for root in roots)
            or any(p.suffix == ".app" for p in path.parents)
        ):
            continue
        bundle = NSBundle.bundleWithURL_(url)
        if (
            bundle is not None and bundle.bundleIdentifier() == bundle_id
            and bundle.objectForInfoDictionaryKey_("CFBundlePackageType") == "APPL"
        ):
            matches[path] = url
    if len(matches) != 1:
        raise TargetUnavailable("Need exactly one installed application in an Applications folder.")
    return next(iter(matches.values()))


def launch_if_needed(bundle_id, pause):
    """Return the launched process or None to use the normal running-app checks."""
    from AppKit import NSRunningApplication, NSWorkspace, NSWorkspaceOpenConfiguration

    if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", bundle_id):
        raise TargetUnavailable("Expected an exact bundle ID, not a path, URL or command.")
    lookup = NSRunningApplication.runningApplicationsWithBundleIdentifier_
    if lookup(bundle_id):
        return None
    if bundle_id.casefold() in _SWITCH_ONLY:
        raise TargetUnavailable("This application may only be switched to when already running.")
    workspace = NSWorkspace.sharedWorkspace()
    url = _installed_url(workspace, bundle_id)
    config = NSWorkspaceOpenConfiguration.configuration()
    config.setCreatesNewApplicationInstance_(False)
    config.setAllowsRunningApplicationSubstitution_(False)
    config.setAddsToRecentItems_(False)
    config.setPromptsUserIfNeeded_(False)
    config.setActivates_(True)
    result = []

    def finished(app, error):
        result.append((app, error))

    # Re-resolve immediately before dispatch. A concurrent start never needs another open.
    if _installed_url(workspace, bundle_id) != url:
        raise TargetUnavailable("Installation changed before launch.")
    if lookup(bundle_id):
        return None
    pause(0)
    deadline = time.monotonic() + 8
    workspace.openApplicationAtURL_configuration_completionHandler_(url, config, finished)
    while not result and time.monotonic() < deadline:
        pause(0.04)
    if not result:
        raise TargetUnavailable("Launch pending. Inspect the app. Do not repeat the launch.")
    app, error = result[0]
    if (
        error is not None or app is None or app.isTerminated() or app.processIdentifier() <= 0
        or app.bundleIdentifier() != bundle_id or app.bundleURL() != url
    ):
        raise TargetUnavailable("Launch result unverified. Inspect the app. Do not relaunch.")
    return app
