from XBotv2.tui.impl.view.display import clip_cells


def test_cell_clipping_keeps_cjk_and_joined_emoji_whole() -> None:
    assert clip_cells("中文应用", 5) == "中文…"
    assert clip_cells("a👩‍💻b", 3) == "a…"
