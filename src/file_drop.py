"""One native Explorer drag, with source selection and destination verification."""

from __future__ import annotations

import re

from .window_layout import WindowLayout
from .window_probe import crop_box, window_image


def _point(bounds, at):
    if len(at) != 2 or not all(type(v) is int and 0 < v < 1000 for v in at):
        raise ValueError("drop_at must be [x,y] inside the destination in 1..999 per thousand")
    x, y, r, b = bounds
    return x + (r - x) * at[0] // 1000, y + (b - y) * at[1] // 1000


class HeaderMissing(ValueError):
    pass


def _same_window(before, after):
    return (before.hwnd, before.pid, before.thread, before.cls) == (
        after.hwnd,
        after.pid,
        after.thread,
        after.cls,
    )


def _title_names_file(title, filename):
    """Match a whole title component, not a suffix, similar name or extra extension."""
    delimiter = r"\s+[-–—|·]\s+"
    dimensions = r"\s+[(（]\s*[1-9]\d*\s*[×x]\s*[1-9]\d*\s*[)）](?=\s|$)"
    return bool(
        re.search(
            rf"(?:^|{delimiter})\*?\s*{re.escape(filename.casefold())}(?:$|{delimiter}|{dimensions})",
            title.strip().casefold(),
        )
    )


def _check_header(agent, image, label, region):
    if not label.strip():
        raise ValueError("Provide the exact visible destination header")
    box = (
        crop_box(region, image.size)
        if region
        else (0, 0, image.width, min(image.height, 180, max(64, image.height // 8)))
    )
    if region and (box[3] - box[1] > max(64, image.height // 3) or box[3] > image.height // 2):
        raise ValueError("Header region must be a narrow band in the upper part of the window.")
    part = image.crop(box)
    hits = agent.view.ocr.search(part, box[:2], "".join(label.casefold().split()))
    exact = [h for h in hits if h["text"].strip() == label.strip()]
    if not exact:
        raise HeaderMissing("Header exact matches=0. Select the intended item and verify first.")
    if len(exact) != 1:
        raise ValueError(
            f"Header exact matches={len(exact)}. Inspect the existing destination, do not drop."
        )
    x, y = exact[0]["center"]
    if not (box[0] <= x < box[2] and box[1] <= y < box[3]):
        raise ValueError("Header hit outside the requested region.")
    return x, y


def _new_filename(ocr, name, before, after, at):
    """A native file field often shows only a name. OCR just its changed line."""
    from PIL import ImageChops

    if before.size != after.size or before.mode != after.mode or not name:
        return False
    w, h = after.size
    dest_y = h * at[1] // 1000
    band = (0, max(0, dest_y - h // 4), w, min(h, dest_y + h // 4))
    delta = ImageChops.difference(before.crop(band), after.crop(band)).convert("L")
    box = delta.point([0 if i < 40 else 255 for i in range(256)]).getbbox()
    if not box:
        return False
    x, y, r, b = box
    height = b - y
    if height < 7 or height > 120 or r - x < 12 or r - x > 1800:
        return False
    pad = max(10, height // 2, (44 - height + 1) // 2)
    region = (
        max(0, x - pad),
        max(0, y + band[1] - pad),
        min(w, r + pad),
        min(h, b + band[1] + pad),
    )

    def present(image):
        return any(
            item["text"].strip().casefold() == name.casefold()
            for item in ocr.read(image.crop(region), region[:2])
        )

    return present(after) and not present(before)


def _preview(file, image, lower=False):
    if file.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}:
        return None
    from PIL import Image

    from .preview_match import preview_match

    if lower:
        image = image.crop((0, image.height * 2 // 3, image.width, image.height))
    with Image.open(file) as source:
        if source.width * source.height > 16000000:
            return None
        return preview_match(source, image)


def _inspect(agent, dest, filename, label, region):
    from .app_switch import _describe

    agent.backend.check_access("read", dest.hwnd)
    image, bounds = window_image(dest.hwnd)
    if _describe(dest.hwnd) != dest:
        raise RuntimeError("Destination changed, refresh windows")
    center = _check_header(agent, image, label, region) if label else None
    return image, bounds, center


def _select_label(
    agent, interaction, dest, file, label, expected, header_region, side_region, info
):
    import win32gui

    from .app_switch import _describe
    from .window_access import verified_label_point

    b = agent.backend
    b.bind_current(dest.title)
    try:
        if b.binding != (dest.hwnd, dest.pid):
            raise RuntimeError("Window changed before selection")
        if not expected:
            b.check_access("control", dest.hwnd)
        get_rect = getattr(win32gui, "GetWindowRect", None)
        rect = get_rect(dest.hwnd) if get_rect else None
        image, bounds, _ = _inspect(agent, dest, file, "", None)
        x, y, _, _ = bounds
        box = (
            crop_box(side_region, image.size)
            if side_region
            else (0, image.height // 12, image.width * 35 // 100, image.height)
        )
        left, top, right, bottom = box
        if side_region and (
            right - left > image.width // 2
            or (right > image.width // 2 and left < image.width // 2)
        ):
            raise ValueError("Choose a bounded left or right navigation pane.")
        hits = agent.view.ocr.search(
            image.crop(box), (x + left, y + top), "".join(label.casefold().split())
        )
        exact = [h["center"] for h in hits if h["text"].strip() == label]
        if len(exact) != 1:
            raise ValueError("No unique matching side-panel item. No input.")
        point = verified_label_point(agent, exact[0], label)
        for px, py in (exact[0], point):
            if not (x + left <= px < x + right and y + top <= py < y + bottom):
                raise RuntimeError("Target moved outside the verified navigation pane.")

        def in_place():
            agent._wait(0)
            b.check_foreground()
            if _describe(dest.hwnd) != dest or (get_rect and get_rect(dest.hwnd) != rect):
                raise RuntimeError("Target changed before selection")

        in_place()
        interaction.active = True
        try:
            interaction.mouse.run("click", points=[point], guard=in_place, wait=agent._wait)
        finally:
            interaction.active = False
        info["selected_label"] = True
        agent._wait(0.45)
        b.check_foreground()
        current = _describe(dest.hwnd)
        if not _same_window(dest, current):
            raise RuntimeError("Destination replaced during selection.")
        # A navigation click can legitimately change the window caption. Only
        # accept it after revalidating the very same window and its new header.
        initial, _, _ = _inspect(agent, current, file, label, header_region)
        return current, initial
    finally:
        b.release_binding()


def drag_file(
    agent,
    interaction,
    path,
    title,
    expect_label,
    header_region,
    drop_at,
    check_only,
    info,
    select_if_needed=False,
    side_region=None,
):
    import win32gui

    from .app_switch import _describe, activate, find_window, refreshed_ref
    from .file_window import _local_file, reveal_file, selected_file
    from .save_dialog import verify_image_file

    file = _local_file(path)
    verify_image_file(file)
    if not agent.view.enabled:
        raise ValueError("Local vision must be enabled to verify a file drop.")
    b = agent.backend
    check = lambda: agent._wait(0)
    dest = _describe(find_window(title))
    label = expect_label.strip()
    expected = b.drop_label(dest.hwnd) if hasattr(b, "drop_label") else ""
    if expected and label != expected:
        raise PermissionError("The destination requires its authorized exact header label")
    if not label and header_region:
        raise ValueError("Supply expect_label when using header_region")
    at = drop_at if drop_at is not None else ([660, 880] if label else [500, 500])
    _point((0, 0, 1000, 1000), at)
    if not check_only:
        b.check_access("drop" if label else "control", dest.hwnd)
    b.check_access("read", dest.hwnd)
    check()
    if check_only:
        image, _, _ = _inspect(agent, dest, file, label, header_region)
        found = _preview(file, image, lower=bool(label))
        return ("Header confirmed. " if label else "") + (
            "Matching image preview visible. No input."
            if found
            else "No confirmed preview. No input. Inspect before retrying."
        )
    # Bring up only an existing window. Do not launch another instance.
    activated = activate(title)
    if not activated.startswith("Active window:") or _describe(dest.hwnd) != dest:
        raise RuntimeError("Cannot verify existing destination. No drag.")
    if label:
        try:
            initial, _, _ = _inspect(agent, dest, file, label, header_region)
        except HeaderMissing:
            if not select_if_needed:
                raise
            current, initial = _select_label(
                agent, interaction, dest, file, label, expected, header_region, side_region, info
            )
            if current.title != dest.title:
                title = refreshed_ref(current)
                info["selected_ref"] = title
            dest = current
        if _preview(file, initial, lower=True):
            return "NOT EXECUTED: a matching preview is already visible. Do not duplicate."
    check()
    selection = reveal_file(b, path, guard=check)
    if not selection.startswith("Explorer selected:"):
        return selection
    layout = WindowLayout()
    status = ""
    restore = ""
    try:
        source = b.binding[0]
        if not source or source == dest.hwnd:
            raise ValueError("Need distinct source and destination windows")
        b.check_access("control", source)
        check()
        if _describe(dest.hwnd) != dest:
            raise RuntimeError("Destination changed before arranging.")
        layout.arrange(source, dest.hwnd)
        agent._wait(0.30)
        before, bounds, anchor = _inspect(agent, dest, file, label, header_region)
        target = _point(bounds, at)
        if label and _preview(file, before, lower=True):
            return "NOT EXECUTED: matching image already visible. Verify the existing draft."
        origin = selected_file(b, path)
        points = [origin, target]
        if _describe(dest.hwnd) != dest or find_window(title) != dest.hwnd:
            raise RuntimeError("Destination changed, no input")
        guard = b.drop_guard(points, title, file_drop=bool(label))
        info.update(points=points, header_verified=bool(label))

        def verify():
            check()
            guard()

        def before_drop():
            guard(True)
            if label:
                _, final, center = _inspect(agent, dest, file, label, header_region)
                if final != bounds:
                    raise InterruptedError("Target moved while dragging")
                if max(abs(center[0] - anchor[0]), abs(center[1] - anchor[1])) > max(
                    8, min(before.size) // 60
                ):
                    raise InterruptedError("Header moved while dragging. Do not release.")
                info["header_at_release"] = True
                check()
                guard(True)

        verify()
        interaction.active = True
        try:
            interaction.mouse.run(
                "drag",
                points=points,
                guard=verify,
                wait=agent._wait,
                cross_window=True,
                before_drop=before_drop,
            )
            info["released"] = True
        finally:
            interaction.active = False
        status = "Mouse released once. Do not repeat or submit."
        try:
            agent._wait(0.65)
            active = win32gui.GetForegroundWindow()
            if active and active not in (dest.hwnd, source) and _describe(active).pid == dest.pid:
                status += " Destination opened a dialog. Leave it pending."
                info["dialog"] = True
            current = _describe(dest.hwnd)
            if not _same_window(dest, current):
                raise RuntimeError("Destination replaced after drop")
            if current.title != dest.title:
                ref = refreshed_ref(current)
                info["new_ref"] = ref
                status += (
                    f" Use vision(focus='{ref}') to inspect the renamed window. Old ref expired."
                )
            if (
                not label
                and _title_names_file(current.title, file.name)
                and not _title_names_file(dest.title, file.name)
            ):
                info["title_changed"] = True
                status += " Destination title now contains the file name."
            else:
                after, _ = window_image(dest.hwnd)
                if label:
                    _check_header(agent, after, label, header_region)
                name_seen = _new_filename(agent.view.ocr, file.name, before, after, at)
                if name_seen:
                    status += " New matching file name visible near the drop. No submit performed."
                    info["new_filename"] = True
                elif _preview(file, after, lower=bool(label)) and not _preview(
                    file, before, lower=bool(label)
                ):
                    status += " New matching image preview visible."
                    info["new_preview"] = True
                else:
                    status += " Preview not verified. Check visually without sending."
        except Exception as exc:  # noqa: BLE001 - never replay after release
            status += f" Preview not verified ({type(exc).__name__}). Inspect, do not retry."
    finally:
        b.release_binding()
        if layout.handles:
            try:
                layout.restore()
                info["restored"] = True
            except RuntimeError:
                info["restored"] = False
                restore = " Original layout not fully restored."
    info["ok"] = bool(
        info.get("new_preview") or info.get("title_changed") or info.get("new_filename")
    )
    return ("executed: " if info["ok"] else "UNVERIFIED: ") + status + restore
