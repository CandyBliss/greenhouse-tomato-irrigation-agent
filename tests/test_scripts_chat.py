import sys

import scripts_chat


def test_terminal_chat_runs_a_pump_fault_flow(monkeypatch, capsys):
    lines = iter(["土壤有点干，帮我补水", "确认", "推进 2 小时", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(lines))
    monkeypatch.setattr(sys, "argv", ["scripts_chat.py", "--scenario", "dry", "--pump-fault"])
    assert scripts_chat.main() == 0
    out = capsys.readouterr().out
    assert "冲突" in out, "the post-irrigation review should catch the pump fault"
    assert "控制器模式：paused" in out
    assert "灌溉记录 1 条" in out
