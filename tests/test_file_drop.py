"""Exercise Explorer drag/drop orchestration without any real windows, files, or input."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

if sys.platform != "win32":
    pytest.skip("Windows desktop only", allow_module_level=True)

from src import app_switch, file_drop, file_window


@pytest.fixture
def session(monkeypatch):
    """A successful reveal and drag by default. Individual tests invalidate one step."""
    state = SimpleNamespace(
        events=[],
        info={},
        phase="initial",
        labels={},
        previews={"released"},
        dialog=False,
        reject_focus=None,
        selection_ok=True,
        restore_ok=True,
        file=Path(r"C:\test\sample.png"),
        source=11,
        dest=app_switch._Window(22, 1201, 442, "Editor", "Preview"),
        origin=(-1375, 470),
        bounds=(-1000, 50, -200, 650),
    )

    def describe(hwnd):
        if hwnd == 33:
            return app_switch._Window(33, 1201, 444, "Dialog", "Attachment")
        assert hwnd == state.dest.hwnd
        return state.dest

    monkeypatch.setattr(app_switch, "_describe", describe)
    monkeypatch.setattr(app_switch, "find_window", lambda title: state.dest.hwnd)

    def activate(title):
        state.events.append("activate")
        return f"Active window: {title}"

    monkeypatch.setattr(app_switch, "activate", activate)
    monkeypatch.setattr(file_window, "_local_file", lambda raw: state.file)
    monkeypatch.setattr("src.save_dialog.verify_image_file", lambda filename: None)
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(GetForegroundWindow=lambda: 33 if state.dialog else state.dest.hwnd),
    )

    def check_access(kind, hwnd):
        state.events.append((kind, hwnd))

    def reveal(backend, path, guard):
        guard()
        state.events.append("reveal")
        backend.binding = (state.source, 501)
        return "Explorer selected: sample.png"

    def selected(backend, path):
        assert state.phase == "arranged"
        assert backend.binding[0] == state.source
        state.events.append("selection-checked")
        if not state.selection_ok:
            raise RuntimeError("selection moved")
        return state.origin

    monkeypatch.setattr(file_window, "reveal_file", reveal)
    monkeypatch.setattr(file_window, "selected_file", selected)

    class Layout:
        handles = ()

        def arrange(self, source, dest):
            assert (source, dest) == (state.source, state.dest.hwnd)
            state.events.append("arrange")
            state.phase = "arranged"
            self.handles = (source, dest)

        def restore(self):
            state.events.append("restore")
            self.handles = ()
            if not state.restore_ok:
                raise RuntimeError("placement changed")

    monkeypatch.setattr(file_drop, "WindowLayout", Layout)

    def capture(hwnd):
        assert hwnd == state.dest.hwnd
        state.events.append(("capture", state.phase))
        img = Image.new("RGB", (800, 600))
        img.info["phase"] = state.phase
        return img, state.bounds

    def preview(path, image, lower=False):
        assert path == state.file
        return image.info["phase"] in state.previews

    def search(part, origin, needle):
        assert needle == "room"
        assert origin == (80, 30) and part.size == (400, 60)
        labels = state.labels.get(state.phase, ["Room"])
        return [{"text": label, "center": (125, 50)} for label in labels]

    monkeypatch.setattr(file_drop, "window_image", capture)
    monkeypatch.setattr(file_drop, "_preview", preview)

    def drop_guard(points, title, *, file_drop=False):
        state.events.append(("guard-created", file_drop))

        def check(final=False):
            state.events.append("before-release" if final else "check")
            if state.reject_focus == ("final" if final else state.phase):
                raise InterruptedError("Focus left the drag windows")

        return check

    def run(action, *, points, guard, wait, cross_window, before_drop, **kwargs):
        assert action == "drag" and cross_window and state.interaction.active
        assert points[0] == state.origin and state.phase == "arranged"
        state.events.append("drag")
        state.phase = "moving"
        guard()
        before_drop()
        state.events.append("release")
        state.phase = "released"

    def unbind():
        state.backend.binding = None
        state.events.append("unbound")

    state.backend = SimpleNamespace(
        check_access=check_access, drop_guard=drop_guard, release_binding=unbind, binding=None
    )
    state.agent = SimpleNamespace(
        backend=state.backend,
        _wait=lambda seconds: None,
        view=SimpleNamespace(enabled=True, ocr=SimpleNamespace(search=search)),
    )
    state.interaction = SimpleNamespace(active=False, mouse=SimpleNamespace(run=run))

    def call(*, label="Room", check_only=False, point=None):
        return file_drop.drag_file(
            state.agent,
            state.interaction,
            str(state.file),
            state.dest.title,
            label,
            [100, 50, 500, 100] if label else None,
            point,
            check_only,
            state.info,
        )

    state.call = call
    return state


@pytest.mark.parametrize("labels", [[], ["Room 2"], ["Room", "Room"]])
def test_header_must_be_an_exact_unique_match_before_source_selection(session, labels):
    s = session
    s.labels["initial"] = labels
    with pytest.raises(ValueError, match="Header"):
        s.call()
    assert not {"reveal", "drag", "release", "arrange"}.intersection(s.events)


def test_rearranged_window_header_rechecked_before_input(session):
    s = session
    s.labels["arranged"] = ["Different recipient"]
    with pytest.raises(ValueError, match="Header"):
        s.call()
    assert "drag" not in s.events and "release" not in s.events
    assert s.events.count("restore") == 1 and s.info["restored"]


def test_source_reverification_never_moves_pointer_on_wrong_selection(session):
    s = session
    s.selection_ok = False
    with pytest.raises(RuntimeError, match="selection moved"):
        s.call()
    assert "drag" not in s.events
    assert not s.info.get("released")
    assert s.events.count("restore") == 1


@pytest.mark.parametrize("phase", ["arranged", "moving", "final"])
def test_focus_stolen_never_completes_drop_and_restores_windows(session, phase):
    s = session
    s.reject_focus = phase
    with pytest.raises(InterruptedError, match="Focus left"):
        s.call()
    assert not s.interaction.active
    assert "release" not in s.events and not s.info.get("released")
    assert s.events.count("drag") == int(phase != "arranged")
    assert s.info["restored"] and s.events.count("restore") == 1


def test_check_only_does_not_activate_or_manipulate_selection(session):
    s = session
    s.previews.add("initial")
    assert "Matching image preview" in s.call(check_only=True)
    assert not {"activate", "reveal", "arrange", "drag", "release"}.intersection(s.events)
    assert ("read", s.dest.hwnd) in s.events and ("drop", s.dest.hwnd) not in s.events


@pytest.mark.parametrize("phase", ["initial", "arranged"])
def test_existing_preview_is_not_dropped_twice(session, phase):
    s = session
    s.previews.add(phase)
    assert "NOT EXECUTED" in s.call()
    assert "release" not in s.events and "drag" not in s.events
    assert s.events.count("restore") == int(phase == "arranged")


def test_success_one_physical_release_and_verified_new_preview(session):
    s = session
    result = s.call()
    assert result.startswith("executed:")
    assert s.info["points"] == [s.origin, (-472, 578)]
    assert ("drop", s.dest.hwnd) in s.events and ("control", s.source) in s.events
    assert all(s.info[k] for k in ("ok", "header_verified", "released", "new_preview", "restored"))
    assert s.events.count("drag") == s.events.count("release") == s.events.count("restore") == 1
    assert s.events.index("before-release") < s.events.index("release") < s.events.index("restore")
    assert s.backend.binding is None and not s.interaction.active


def test_changed_header_after_release_does_not_replay(session):
    s = session
    s.labels["released"] = ["Unknown"]
    assert s.call().startswith("UNVERIFIED")
    assert s.info["released"] and not s.info["ok"] and s.info["restored"]
    assert s.events.count("release") == s.events.count("drag") == 1


def test_failed_layout_restore_does_not_hide_completed_release(session):
    s = session
    s.restore_ok = False
    result = s.call(label="")
    assert "not fully restored" in result
    assert s.info["released"] and not s.info["restored"]
    assert s.info["points"][-1] == (-600, 350)
    assert s.events.count("release") == 1 and ("control", s.dest.hwnd) in s.events


def test_absent_preview_after_drop_is_uncertain_not_automatic_success(session):
    s = session
    s.previews.clear()
    result = s.call()
    assert result.startswith("UNVERIFIED")
    assert s.info["released"] and not s.info["ok"]
    assert s.events.count("release") == s.events.count("restore") == 1


def test_confirmation_dialog_is_left_pending_without_input(session):
    s = session
    s.dialog = True
    s.previews.clear()
    result = s.call()
    assert s.info["dialog"] and "pending" in result
    assert s.events.count("release") == 1 and s.events.count("restore") == 1


@pytest.mark.parametrize("point", [[0, 500], [400, 1000], [True, 10], [1.5, 2], [400]])
def test_invalid_position_never_opens_or_rearranges_explorer(session, point):
    with pytest.raises(ValueError, match="drop_at"):
        session.call(point=point)
    assert not session.events


def test_source_reveal_failure_cannot_rearrange_or_attempt_drag(session, monkeypatch):
    monkeypatch.setattr(
        file_window, "reveal_file", lambda *args, **kwargs: "UNVERIFIED: no selected row"
    )
    result = session.call()
    assert result.startswith("UNVERIFIED")
    assert not {"arrange", "drag", "release"}.intersection(session.events)


def test_partial_arrangement_is_restored_while_preserving_original_error(session, monkeypatch):
    arrange = file_drop.WindowLayout.arrange

    def partial(layout, src, dest):
        arrange(layout, src, dest)
        raise RuntimeError("display changed")

    monkeypatch.setattr(file_drop.WindowLayout, "arrange", partial)
    with pytest.raises(RuntimeError, match="display changed"):
        session.call()
    assert session.events.count("restore") == 1 and session.info["restored"]
    assert "drag" not in session.events and "release" not in session.events


def test_destination_changed_after_select_is_never_used(session, monkeypatch):
    from dataclasses import replace

    select = file_window.selected_file

    def replace_window(*args, **kwargs):
        point = select(*args, **kwargs)
        session.dest = replace(session.dest, pid=session.dest.pid + 1)
        return point

    monkeypatch.setattr(file_window, "selected_file", replace_window)
    with pytest.raises(RuntimeError, match="Destination"):
        session.call()
    assert session.info["restored"] and session.events.count("restore") == 1
    assert "drag" not in session.events and not session.info.get("released")


def test_recipient_changes_during_drag_rejects_release(session):
    session.labels["moving"] = ["Different"]
    with pytest.raises(ValueError, match="Header"):
        session.call()
    assert not session.backend.binding
    assert "release" not in session.events
    assert session.events.count("unbound") == 1 and session.info["restored"]


def test_explicit_selection_only_opens_one_exact_visible_row(session, monkeypatch):
    from src import window_access

    s = session
    orig_run = s.interaction.mouse.run
    s.backend.drop_label = lambda h: "Room"
    s.backend.bind_current = lambda label: setattr(s.backend, "binding", (s.dest.hwnd, s.dest.pid))
    s.backend.check_foreground = lambda: None

    def search(part, origin, needle):
        if part.size == (280, 550):
            return [{"text": "Room", "center": (-840, 180)}]
        return [] if s.phase == "initial" else [{"text": "Room", "center": (125, 50)}]

    s.agent.view.ocr.search = search
    monkeypatch.setattr(window_access, "verified_label_point", lambda a, p, label: p)

    def run(action, **kwargs):
        if action == "click":
            assert kwargs["points"] == [(-840, 180)]
            kwargs["guard"]()
            s.events.append("select-allowed")
            s.phase = "picked"
        else:
            orig_run(action, **kwargs)

    s.interaction.mouse.run = run
    answer = file_drop.drag_file(
        s.agent,
        s.interaction,
        str(s.file),
        s.dest.title,
        "Room",
        None,
        None,
        False,
        s.info,
        select_if_needed=True,
    )
    assert answer.startswith("executed:") and s.info["header_at_release"]
    assert s.events.count("select-allowed") == s.events.count("release") == 1
    assert s.events.index("select-allowed") < s.events.index("reveal")


def test_wrong_configured_drop_target_blocks_before_focusing(session):
    s = session
    s.backend.drop_label = lambda h: "Other"
    with pytest.raises(PermissionError):
        s.call()
    assert not s.events
