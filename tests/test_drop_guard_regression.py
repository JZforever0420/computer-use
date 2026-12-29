"""Regression scenarios for ambiguous identity and changing windows. No live UI."""

import sys
from dataclasses import replace

import pytest
from PIL import Image

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

import test_file_drop

from src import app_switch, file_drop, window_access

session = test_file_drop.session


@pytest.mark.parametrize("x", [144, 360, 700])
def test_header_may_start_at_eighteen_percent_or_elsewhere(session, x):
    s = session
    image = Image.new("RGB", (800, 600))
    s.agent.view.ocr.search = lambda *args: [{"text": "Room", "center": (x, 42)}]
    assert file_drop._check_header(s.agent, image, "Room", None) == (x, 42)


@pytest.mark.parametrize("region", [[0, 0, 1000, 1000], [200, 760, 500, 80]])
def test_body_text_cannot_be_passed_as_a_header_region(session, region):
    s = session
    s.agent.view.ocr.search = lambda *args: pytest.fail("not a header")
    with pytest.raises(ValueError, match="Header region"):
        file_drop._check_header(s.agent, Image.new("RGB", (1000, 900)), "Room", region)


@pytest.mark.parametrize("decoy", ["Room 2", "Room.Team", "@Room", "room", "Ro0m", "Room(3)"])
def test_approximate_label_is_never_selected_or_dropped(session, decoy):
    s = session
    s.labels["initial"] = [decoy]
    with pytest.raises(file_drop.HeaderMissing):
        s.call()
    assert not {"reveal", "release", "drag"}.intersection(s.events)


def test_target_region_changed_before_release_restores_and_unpins(session, monkeypatch):
    s = session
    capture = file_drop.window_image

    def moving(hwnd):
        img, bounds = capture(hwnd)
        if s.phase == "moving":
            return img, tuple(x + 60 for x in bounds)
        return img, bounds

    monkeypatch.setattr(file_drop, "window_image", moving)
    with pytest.raises(InterruptedError, match="Target moved"):
        s.call()
    assert s.info["restored"] and s.backend.binding is None
    assert "release" not in s.events and s.events.count("unbound") == 1


def test_same_label_at_different_place_during_drag_is_not_accepted(session):
    s = session

    def search(*args):
        return [{"text": "Room", "center": (400 if s.phase == "moving" else 125, 50)}]

    s.agent.view.ocr.search = search
    with pytest.raises(InterruptedError, match="Header moved"):
        s.call()
    assert "release" not in s.events
    assert s.info["restored"] and s.backend.binding is None


@pytest.mark.parametrize("phase", ["arranged", "moving", "final"])
def test_interruption_unpins_explorer_exactly_once(session, phase):
    s = session
    s.reject_focus = phase
    with pytest.raises(InterruptedError):
        s.call()
    assert s.info["restored"] and s.backend.binding is None
    assert "release" not in s.events and s.events.count("unbound") == 1


@pytest.fixture
def side(session, monkeypatch):
    s = session
    s.backend.bind_current = lambda title: setattr(s.backend, "binding", (s.dest.hwnd, s.dest.pid))
    s.backend.check_foreground = lambda: None
    s.backend.drop_label = lambda hwnd: "Room"
    s.rename = {"title": "Room - Preview"}
    s.side_labels = ["Room"]
    s.selected_center = (-840, 180)
    s.correction = lambda pt: pt
    s.selected_header = "Room"
    monkeypatch.setattr(app_switch, "_describe", lambda h: s.dest)
    s.refreshed = []

    def search(part, origin, needle):
        if origin[0] < 0:  # absolute coordinates inside the navigation pane
            return [{"text": t, "center": s.selected_center} for t in s.side_labels]
        if s.phase == "initial":
            return []
        return [{"text": s.selected_header, "center": (144, 40)}]

    s.agent.view.ocr.search = search
    monkeypatch.setattr(window_access, "verified_label_point", lambda a, p, label: s.correction(p))
    monkeypatch.setattr(app_switch, "refreshed_ref", lambda w: s.refreshed.append(w) or "w191")
    drag = s.interaction.mouse.run

    def run(action, **kwargs):
        if action == "click":
            kwargs["guard"]()
            s.events.append("select-row")
            s.dest = replace(s.dest, **s.rename)
            s.phase = "picked"
        else:
            drag(action, **kwargs)

    s.interaction.mouse.run = run
    origin_guard = s.backend.drop_guard

    def drop_guard(points, title, **kwargs):
        if s.rename.get("title"):
            assert title == "w191"
        return origin_guard(points, title, **kwargs)

    s.backend.drop_guard = drop_guard

    def select(side_region=None):
        return file_drop.drag_file(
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
            side_region=side_region,
        )

    s.select = select
    return s


def test_only_navigation_may_refresh_window_title_after_confirming_header(side):
    s = side
    assert s.select().startswith("executed:")
    assert s.info["selected_ref"] == "w191" and s.refreshed == [s.dest]
    assert s.events.count("select-row") == s.events.count("release") == 1
    assert s.info["header_at_release"] and s.info["restored"] and not s.backend.binding


@pytest.mark.parametrize("field", ["pid", "thread", "cls", "hwnd"])
def test_selection_never_accepts_changed_identity(side, field):
    s = side
    s.rename = {field: 1111 if field != "cls" else "Unrelated"}
    with pytest.raises(RuntimeError, match="replaced"):
        s.select()
    assert not {"drag", "release", "reveal"}.intersection(s.events)
    assert not s.refreshed and s.backend.binding is None


def test_retitle_without_exact_header_does_not_authorize_drag(side):
    side.selected_header = "Room (group)"
    with pytest.raises(file_drop.HeaderMissing):
        side.select()
    assert not side.refreshed and "reveal" not in side.events and not side.backend.binding


@pytest.mark.parametrize("names", [["Room 1"], ["Room", "Room"], ["@Room", "room"]])
def test_ambiguous_or_similar_sidebar_labels_never_trigger_input(side, names):
    side.side_labels = names
    with pytest.raises(ValueError, match="unique"):
        side.select()
    assert not {"select-row", "reveal", "release"}.intersection(side.events)
    assert not side.backend.binding


def test_revised_click_must_stay_inside_original_pane(side):
    side.correction = lambda p: (p[0] + 135, p[1])
    with pytest.raises(RuntimeError, match="outside"):
        side.select()
    assert "select-row" not in side.events and not side.backend.binding


def test_navigation_position_tied_to_live_window_rectangle(side, monkeypatch):
    rects = iter((side.bounds, (-980, 50, -180, 650)))
    monkeypatch.setattr(
        sys.modules["win32gui"], "GetWindowRect", lambda h: next(rects), raising=False
    )
    with pytest.raises(RuntimeError, match="changed before selection"):
        side.select()
    assert "select-row" not in side.events and not side.backend.binding


def test_explicit_right_pane_supported(side):
    side.selected_center = (-300, 200)
    assert side.select([650, 100, 350, 900]).startswith("executed:")
    assert side.info["new_preview"]


@pytest.mark.parametrize(
    "title",
    [
        "notsample.png - Editor",
        "sample.png.bak - Viewer",
        "Copy of sample.png - Viewer",
        "sample.png (2)",
        "sample.png.webp",
    ],
)
def test_changed_title_containing_a_different_filename_is_not_evidence(session, monkeypatch, title):
    s = session
    s.previews.clear()
    monkeypatch.setattr(
        app_switch,
        "_describe",
        lambda h: replace(s.dest, title=title) if s.phase == "released" else s.dest,
    )
    monkeypatch.setattr(app_switch, "refreshed_ref", lambda current: "w231")
    result = s.call(label="")
    assert result.startswith("UNVERIFIED") and "w231" in result
    assert not s.info.get("title_changed") and s.events.count("release") == 1


def test_exact_new_document_title_confirms_file_only_without_header(session, monkeypatch):
    s = session
    s.previews.clear()
    monkeypatch.setattr(
        app_switch,
        "_describe",
        lambda h: (
            replace(s.dest, title="*sample.png - Editor") if s.phase == "released" else s.dest
        ),
    )
    monkeypatch.setattr(app_switch, "refreshed_ref", lambda current: "w66")
    assert s.call(label="").startswith("executed:")
    assert s.info["title_changed"] and s.events.count("release") == 1


def test_same_process_modal_alone_is_not_success(session):
    session.dialog = True
    session.previews.clear()
    result = session.call()
    assert result.startswith("UNVERIFIED") and session.info["dialog"]
    assert session.info["released"] and not session.info["ok"]


@pytest.mark.parametrize(
    "title",
    [
        "回归 测试 01.png (413×626) 和另外 1 个页面 - 个人 - Microsoft\u200b Edge",
        "回归 测试 01.png (413 x 626) plus another page",
        "Preview — 回归 测试 01.png （413×626）",
        "回归 测试 01.png",
    ],
)
def test_localized_dimension_suffix_preserves_filename_evidence(title):
    assert file_drop._title_names_file(title, "回归 测试 01.png")
    assert not file_drop._title_names_file(title, "01.png")
    assert not file_drop._title_names_file(title, "测试 01.png")
