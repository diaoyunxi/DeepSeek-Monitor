"""主循环单轮只处理前 3 个新对话时，其余对话不能被快照吸收。"""
import json
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pytest

import deepseek_monitor as m

signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _config(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"phone": "13800000000", "login_type": "code", "code": "123456"}), encoding="utf-8")
    return str(p)


class FakeDriver:
    def refresh(self):
        pass


def _monitor(monkeypatch, tmp_path, script):
    mon = m.DeepSeekMonitor(_config(tmp_path))
    mon.authorized_senders = sorted({t for item in script if not isinstance(item, Exception) for t, _ in item})
    st = {"round": 0, "executed": []}
    mon.driver = FakeDriver()
    monkeypatch.setattr(mon, "login", lambda: True)
    monkeypatch.setattr(mon, "shutdown", lambda: None)
    monkeypatch.setattr(mon, "_click_conversation", lambda title: True)
    monkeypatch.setattr(mon, "_get_latest_message", lambda fallback_title="": fallback_title)
    monkeypatch.setattr(mon, "_send_response", lambda text: True)
    monkeypatch.setattr(mon, "_execute_bash_command", lambda c: st["executed"].append(c) or ("ok", "", 0))

    def fake_conversations():
        i = st["round"]
        st["round"] += 1
        if i >= len(script):
            raise KeyboardInterrupt
        item = script[i]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(mon, "_get_conversations", fake_conversations)
    monkeypatch.setattr(m.time, "sleep", lambda _s: None)
    return mon, st


def test_more_than_three_new_conversations_are_all_processed(monkeypatch, tmp_path):
    base = [("seed", "c0")]
    full = base + [(f"@echo c{i}", f"c{i}") for i in range(1, 6)]
    # 稳定基线两轮，随后一次性出现 5 个新对话，之后保持完整列表
    script = [base, base, full, full, full, full]
    mon, st = _monitor(monkeypatch, tmp_path, script)
    mon.run()
    assert sorted(st["executed"]) == [f"echo c{i}" for i in range(1, 6)]
