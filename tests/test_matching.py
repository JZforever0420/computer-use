"""Text discovery tests. Approximate hints cannot authorize a desktop action."""

from types import SimpleNamespace

import pytest
from PIL import Image

from src.edge import EdgeView
from src.matching import fold, similar_labels
from src.models import Element, Observation
from src.skill import select


@pytest.mark.parametrize(
    ("label", "query"),
    [
        ("姓名（Ａ）：　输入", "姓名(A): 输入"),
        ("【文 档】\u200b  ２３。", "[文档]23."),
        ("“Quick　Find”　／　编辑…", '"quick find"/编辑...'),
        ("录入、提交！", "录入,提交!"),
        ("Open—File", "open-file"),
        ("文件「另存为」", '文件"另存为"'),
    ],
)
def test_fold_punctuation_width_and_whitespace(label, query):
    assert fold(label) == fold(query)


@pytest.mark.parametrize(
    ("a", "b"), [("A+B", "AB"), ("1.2", "12"), ("user", "@user"), ("a-b", "ab")]
)
def test_do_not_drop_meaningful_symbols(a, b):
    assert fold(a) != fold(b)


def desktop(names=(), visuals=()):
    elements = [
        Element(
            id=f"e{i}",
            name=n,
            bounds=(30, 20 * i, 12, 12),
            role="ButtonControl",
            actions=["invoke"],
        )
        for i, n in enumerate(names, 1)
    ]
    calls = []

    def capture(region):
        calls.append(region)
        return Image.new("RGB", (250, 120)), (-120, 40)

    def recognize(image, origin, needle):
        return [
            {"text": n, "center": (origin[0] + 20 * i, origin[1] + 30)}
            for i, n in enumerate(visuals, 1)
            if needle in "".join(n.casefold().split())
        ]

    backend = SimpleNamespace(observe=lambda: Observation(elements=elements), capture=capture)
    return EdgeView(backend, ocr=SimpleNamespace(search=recognize)), elements, calls


def test_tree_exact_before_focused_substring_and_limit():
    view, elements, calls = desktop(["另存为副本", "另存为", "另存未"])
    elements[0].focused = True
    obs, text = view.read(query="另 存 为", limit=1)
    assert [el.name for el in obs.elements] == ["另存为"]
    assert obs.truncated and "另存未" not in text
    assert not calls


def test_tree_normalization_retains_original_name_alias_and_value():
    view, elements, calls = desktop(["文件（1）", "发送", "字段"])
    elements[1].aliases = ["Ｐｏｓｔ！"]
    elements[2].value = "Ａ：９"
    for i, query in enumerate(("文件(1)", "post!", "a:9")):
        obs, _ = view.read(query=query)
        assert obs.elements == [elements[i]]
    assert not calls


def test_tree_typo_hints_exclude_value_and_outside_region():
    view, elements, calls = desktop(["下载文挡", "下载文档", "其他"])
    elements[0].value = "下载文党"
    obs, text = view.read("tree", query="下载文档", region=(0, 0, 90, 35))
    assert "下载文挡" in text and "下载文党" not in text and "e1" not in text
    assert not calls and not obs.elements and not obs.targets
    with pytest.raises(ValueError):
        select(obs, "click", "下载文档")
    with pytest.raises(ValueError):
        select(obs, "click", "e1")


def test_visual_direct_hit_beats_tree_suggestion_and_keeps_signed_origin():
    view, _, calls = desktop(["下载文挡"], ["下载文档备份", "下载文档", "下载文党"])
    region = (-120, 40, 250, 120)
    obs, text = view.read(query="下载文档", limit=1, region=region)
    assert calls == [region]
    assert obs.targets[0].label == "下载文档" and obs.targets[0].center == (-80, 70)
    assert obs.truncated and "下载文挡" not in text and "下载文党" not in text


def test_visual_width_match_precedes_plain_substrings_but_has_no_implicit_recipient():
    view, _, _ = desktop(visuals=["send to Team", "Ｔｅａｍ"])
    obs, text = view.read("ocr", query="Team")
    assert [item.label for item in obs.targets] == ["Ｔｅａｍ", "send to Team"]
    assert "Ｔｅａｍ" in text
    with pytest.raises(ValueError):
        select(obs, "click", "Team")


def test_ocr_fuzzy_produces_bounded_text_only_hints():
    view, _, calls = desktop(
        visuals=["Download repotr", "Download reports", "Download rePort2", "Download reporf"]
    )
    # A substring suppresses approximate hints.
    obs, text = view.read("ocr", query="Download report")
    assert [t.label for t in obs.targets] == ["Download reports", "Download rePort2"]
    assert "reporf" not in text and "repotr" not in text
    obs, text = view.read("ocr", query="Download rePory", limit=1)
    assert "Similar" in text and "@" not in text and "v2" not in text
    assert "rePort2" not in text and not obs.targets and not obs.elements
    assert len(calls) == 2
    with pytest.raises(ValueError):
        select(obs, "click", "Download rePory")


def test_short_queries_changed_numbers_and_noise_are_not_guesses():
    for query, label in [
        ("保存", "保留"),
        ("Team", "Tea2"),
        ("Name", "Nami"),
        ("转到第4页", "转到第5页"),
        ("123456", "123458"),
        ("Switchwindow", "Public settings"),
    ]:
        assert similar_labels(fold(query), [label]) == []


def test_fuzzy_suggestions_are_limited_and_deduplicated():
    labels = [
        "调试工具栏",
        "调 试 工 具 栏",
        "测试工具箱",
        "调试工具蓝",
        "调试工具项",
        "调试工具筐",
    ]
    suggestions = similar_labels(fold("调试工具箱"), labels, 20)
    assert len(suggestions) == 3 and len(set(map(fold, suggestions))) == 3


def test_native_miss_does_not_skip_existing_ocr_fallback():
    view, _, calls = desktop()

    def search(img, origin, needle):
        return [{"text": "使田说明" if not needle else "使用说明", "center": (-80, 46)}]

    view.ocr = SimpleNamespace(search=search, using_native=True)
    obs, text = view.read("ocr", query="使用说明")
    assert len(calls) == 1
    assert [t.label for t in obs.targets] == ["使用说明"]
    assert "使田说明" not in text
