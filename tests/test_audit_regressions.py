"""审查回归用例：主循环状态机、授权配置、配置校验、进程清理范围、命令白名单。

运行：python -m pytest tests -q
"""

import json
import signal
import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import deepseek_monitor as m

# 模块导入时注册了 SIGINT/SIGTERM handler，测试中还原，避免吞掉 pytest 的中断信号
signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.signal(signal.SIGTERM, signal.SIG_DFL)


def write_config(tmp_path, **extra):
    p = tmp_path / "config.json"
    cfg = {"phone": "13800000000", "login_type": "code", "code": "123456"}
    cfg.update(extra)
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return str(p)


class FakeDriver:
    def refresh(self):
        pass


def make_monitor(monkeypatch, config_path, script):
    """真实 DeepSeekMonitor + 真实 run() 主循环，只替换不触网的页面/驱动/耗时操作"""
    mon = m.DeepSeekMonitor(config_path)
    st = {"round": 0, "executed": [], "clicked": []}
    mon.driver = FakeDriver()
    monkeypatch.setattr(mon, "login", lambda: True)
    monkeypatch.setattr(mon, "shutdown", lambda: None)
    monkeypatch.setattr(mon, "_click_conversation", lambda title: (st["clicked"].append(title), True)[1])
    monkeypatch.setattr(mon, "_get_latest_message", lambda fallback_title="": fallback_title)
    monkeypatch.setattr(mon, "_send_response", lambda text: True)

    def fake_exec(command):
        st["executed"].append(command)
        return f"result of {command}", "", 0

    monkeypatch.setattr(mon, "_execute_bash_command", fake_exec)

    def fake_conversations():
        i = st["round"]
        st["round"] += 1
        if i >= len(script):
            raise KeyboardInterrupt  # 让 run() 走正常收尾分支
        item = script[i]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(mon, "_get_conversations", fake_conversations)
    monkeypatch.setattr(m.time, "sleep", lambda _s: None)
    return mon, st


# ---------------------------------------------------------------- 主循环状态机


def test_refresh_blip_does_not_replay_history(monkeypatch, tmp_path):
    """列表短暂为空/不完整时，已处理记录不能被清空，否则历史 @ 命令会重放"""
    script = [
        [("@echo hello", "c1")],
        [("@echo hello", "c1"), ("@echo world", "c2")],
        [],  # 页面刷新抖动
        [("@echo hello", "c1"), ("@echo world", "c2")],
    ]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert st["executed"] == ["echo world"]  # 只有新对话 c2 被执行一次
    assert "c1" in mon.processed_conversations and "c2" in mon.processed_conversations


def test_partial_list_does_not_drop_processed(monkeypatch, tmp_path):
    """只取到部分对话时，不能把其它已处理对话的记录裁掉"""
    script = [
        [("@echo a", "c1")],
        [("@echo a", "c1"), ("@echo b", "c2")],
        [("@echo a", "c1")],  # c2 暂时不在列表里
        [("@echo a", "c1"), ("@echo b", "c2")],
    ]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert st["executed"] == ["echo b"]
    assert "c2" in mon.processed_conversations


def test_empty_list_keeps_last_snapshot(monkeypatch, tmp_path):
    script = [[("@echo a", "c1")], [], [("@echo a", "c1")]]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert mon.last_conversations == {"c1"}
    assert st["executed"] == []


def test_mark_processed_bounds_memory(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path))
    mon._max_processed = 3
    for i in range(10):
        mon._mark_processed(f"c{i}")
    assert len(mon.processed_conversations) == 3
    assert mon.processed_conversations == {"c7", "c8", "c9"}


def test_pending_retry_cleared_after_processing(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path))
    mon._pending_retry.add("c1")
    mon._mark_processed("c1")
    assert "c1" not in mon._pending_retry


# ---------------------------------------------------------------- 授权配置


def test_string_sender_is_single_entry_not_substring(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path, authorized_senders="admin"))
    assert mon.authorized_senders == ["admin"]
    assert mon._is_authorized("admin") is True
    assert mon._is_authorized("a") is False  # 原先 "a" 是 "admin" 的子串会被放行
    assert mon._is_authorized("min") is False
    assert mon._is_authorized("other") is False


def test_list_senders_and_empty_list(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path, authorized_senders=["a", "b"]))
    assert mon._is_authorized("a") is True
    assert mon._is_authorized("c") is False
    mon2 = m.DeepSeekMonitor(write_config(tmp_path, authorized_senders=[]))
    assert mon2._is_authorized("any") is True


def test_invalid_sender_type_fails_closed(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path, authorized_senders=123))
    assert mon.authorized_senders is None
    assert mon._is_authorized("anything") is False


def test_unauthorized_conversation_does_not_execute(monkeypatch, tmp_path):
    script = [[], [("a", "c1")]]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path, authorized_senders="admin"), script)
    monkeypatch.setattr(mon, "_get_latest_message", lambda fallback_title="": "@echo hi")
    mon.run()
    assert st["executed"] == []
    assert "c1" in mon.processed_conversations  # 标记已处理，避免每轮重复判定


# ---------------------------------------------------------------- 配置校验


def test_login_type_enum(tmp_path):
    p = write_config(tmp_path, login_type="qr")
    with pytest.raises(ValueError, match="login_type"):
        m.DeepSeekMonitor(p)
    with pytest.raises(ValueError, match="login_type"):
        m.DeepSeekMonitor(p)._load_config(p)


def test_login_type_valid_values(tmp_path):
    assert m.DeepSeekMonitor(write_config(tmp_path, login_type="code")).config["login_type"] == "code"
    cfg = {"phone": "13800000000", "login_type": "password", "password": "p"}
    p = tmp_path / "pw.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    assert m.DeepSeekMonitor(str(p)).config["login_type"] == "password"


def test_missing_required_fields(tmp_path):
    for cfg in (
        {"login_type": "code", "code": "1"},
        {"phone": "1", "login_type": "code"},
        {"phone": "1", "login_type": "password"},
    ):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        with pytest.raises(ValueError):
            m.DeepSeekMonitor(str(p))


# ---------------------------------------------------------------- 进程清理


def test_process_cleanup_is_scoped(monkeypatch, tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path, profile_dir="./my_profile"))
    calls = []
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **kw: calls.append((a, kw)))
    mon._kill_stale_processes()
    assert len(calls) == 2
    patterns = [a[0] for a, _ in calls]
    assert not any("chrome|chromedriver" in " ".join(p) for p in patterns)
    assert "--user-data-dir=" in " ".join(patterns[0])
    assert "-x" in patterns[1] and "chromedriver" in patterns[1]
    assert all(kw.get("check") is False for _, kw in calls)


# ---------------------------------------------------------------- 命令白名单（防回归）


def test_command_whitelist_still_enforced(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path))
    assert mon._validate_command("ls -la")[0] is True
    assert mon._validate_command("echo 'a;b'")[0] is True  # shell=False 后元字符只是字面量
    for bad in ("/bin/ls", "./ls", "python3 -c 'x'", "rm -rf /", "", "   "):
        assert mon._validate_command(bad)[0] is False, bad
    assert mon._validate_command("ls " + "a" * 2000)[0] is False


def test_execute_command_rejects_non_whitelisted(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path))
    out, err, rc = mon._execute_bash_command("python3 -c 'print(1)'")
    assert rc == 1 and "命令被拒绝" in err and out == ""


# ---------------------------------------------------------------- CI 门禁静态检查


def test_ci_gates_are_effective():
    root = Path(__file__).resolve().parent.parent
    ci = (root / ".github/workflows/python-ci.yml").read_text(encoding="utf-8")
    assert "|| true" not in ci  # 不再吞掉 bandit 失败
    assert "pytest tests" in ci
    assert "pip install ruff bandit pytest" in ci
    assert "-x ./tests" in ci  # bandit 排除测试目录中的 assert
