"""审查回归用例：主循环状态机、授权配置、配置校验、进程清理范围、命令白名单。

运行：python -m pytest tests -q
"""

import io
import json
import os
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
    # 主循环状态机用例默认授权脚本里出现的标题；显式配置
    # authorized_senders 的用例不受影响。
    if not mon.authorized_senders:
        mon.authorized_senders = sorted(
            {title for item in script if not isinstance(item, Exception) for title, _ in item}
        )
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


# 首轮基线需要连续两次相同的非空列表（确认列表完整），
# 下面各脚本开头两项即"稳定基线期"。
def test_refresh_blip_does_not_replay_history(monkeypatch, tmp_path):
    """列表短暂为空/不完整时，已处理记录不能被清空，否则历史 @ 命令会重放"""
    base = [("@echo hello", "c1")]
    script = [
        base,
        base,  # 首次运行：稳定基线
        [("@echo hello", "c1"), ("@echo world", "c2")],
        [],  # 页面刷新抖动
        [("@echo hello", "c1"), ("@echo world", "c2")],
    ]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert st["executed"] == ["echo world"]  # 只有新对话 c2 被执行一次
    assert "c1" in mon.processed_conversations and "c2" in mon.processed_conversations


def test_more_than_three_new_conversations_are_all_processed(monkeypatch, tmp_path):
    """一轮超过 3 个新对话时，剩余对话不应被 last_conversations 吞掉"""
    base = [("@echo seed", "c0")]
    full = base + [(f"@echo c{i}", f"c{i}") for i in range(1, 6)]
    script = [base, base, full, full, full, full]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert set(st["executed"]) == {f"echo c{i}" for i in range(1, 6)}
    assert len(st["executed"]) == 5


def test_partial_list_does_not_drop_processed(monkeypatch, tmp_path):
    """只取到部分对话时，不能把其它已处理对话的记录裁掉"""
    base = [("@echo a", "c1")]
    script = [
        base,
        base,
        [("@echo a", "c1"), ("@echo b", "c2")],
        [("@echo a", "c1")],  # c2 暂时不在列表里
        [("@echo a", "c1"), ("@echo b", "c2")],
    ]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert st["executed"] == ["echo b"]
    assert "c2" in mon.processed_conversations


def test_empty_list_keeps_last_snapshot(monkeypatch, tmp_path):
    base = [("@echo a", "c1")]
    script = [base, base, [], [("@echo a", "c1")]]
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
    # 空/缺失名单必须 fail closed，不能放行所有标题
    mon2 = m.DeepSeekMonitor(write_config(tmp_path, authorized_senders=[]))
    assert mon2._is_authorized("any") is False
    mon3 = m.DeepSeekMonitor(write_config(tmp_path))
    assert mon3._is_authorized("any") is False


def test_invalid_sender_type_fails_closed(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path, authorized_senders=123))
    assert mon.authorized_senders is None
    assert mon._is_authorized("anything") is False


def test_unauthorized_conversation_does_not_execute(monkeypatch, tmp_path):
    base = [("seed", "c0")]
    script = [base, base, [("seed", "c0"), ("a", "c1")]]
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
    # 不再用 pkill -x chromedriver 误杀同主机其它 Selenium 会话
    assert len(calls) == 1
    args, kw = calls[0]
    cmd = args[0]
    assert cmd[:4] == ["pkill", "-9", "-f", "--"]
    pattern = cmd[4]
    profile = mon.profile_dir
    # 精确断言匹配表达式只针对本 monitor 的 profile，且有路径边界，
    # 不能出现 "chrome|chromedriver" 之类的宽泛替代分支。
    assert pattern.startswith("--user-data-dir=")
    assert profile.replace("-", r"\-") in pattern or profile in pattern
    assert pattern.endswith(r"([[:space:]]|$)"), "缺少路径边界，会误杀同前缀的其它 profile"
    assert "chrome|chromedriver" not in pattern
    assert "|chrome" not in pattern
    assert kw.get("check") is False


def test_only_own_chromedriver_is_killed(monkeypatch, tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path))
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **kw: None)
    killed = []
    monkeypatch.setattr(m.os, "kill", lambda pid, sig: killed.append(pid))
    # pid 对应进程不是 chromedriver 时不杀（防止 PID 复用误杀无关进程）
    mon._driver_pid = 999999
    monkeypatch.setattr("builtins.open", lambda *a, **k: io.BytesIO(b"/usr/bin/python3\0"))
    mon._kill_stale_processes()
    assert killed == []

    monkeypatch.setattr("builtins.open", lambda *a, **k: io.BytesIO(b"/usr/local/bin/chromedriver\0--port=9515"))
    mon._kill_stale_processes()
    assert killed == [999999]
    assert killed[0] == mon._driver_pid


def test_profile_path_is_normalized_for_launch_and_cleanup(monkeypatch, tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path, profile_dir="./my_profile"))
    assert mon.profile_dir == os.path.abspath("./my_profile")
    captured = {}

    class FakeWebDriver:
        def set_page_load_timeout(self, _):
            pass

        def implicitly_wait(self, _):
            pass

    monkeypatch.setattr(m.webdriver, "Chrome", lambda service, options: FakeWebDriver())
    monkeypatch.setattr(m, "Service", lambda executable_path: type("S", (), {"process": None})())
    monkeypatch.setattr(m.Options, "add_argument", lambda self, a: captured.setdefault("args", []).append(a))
    mon._setup_driver()
    assert f"--user-data-dir={mon.profile_dir}" in captured["args"]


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


# ---------------------------------------------------------------- 评审意见补充回归


def test_first_poll_waits_for_stable_list(monkeypatch, tmp_path):
    """首轮列表为空/不完整时不能标记完成，否则历史 @ 命令会被重放"""
    script = [
        [],
        [("@echo old", "c1")],
        [("@echo old", "c1")],  # 稳定后才建立基线
    ]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert mon.is_first_run is False
    assert mon.last_conversations == {"c1"}
    assert st["executed"] == [], "基线建立前不能执行任何历史命令"


def test_first_poll_empty_never_establishes_baseline(monkeypatch, tmp_path):
    script = [[], [], []]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    mon.run()
    assert mon.is_first_run is True
    assert mon.last_conversations == set()
    assert st["executed"] == []


def test_missing_authorized_senders_blocks_execution(monkeypatch, tmp_path):
    base = [("seed", "c0")]
    script = [base, base, [("seed", "c0"), ("@echo hi", "c1")]]
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    # 夹具会为状态机用例自动授权，此处显式还原为"配置缺失"语义
    mon.authorized_senders = []
    monkeypatch.setattr(mon, "_get_latest_message", lambda fallback_title="": "@echo hi")
    mon.run()
    assert st["executed"] == []


def test_mark_processed_bounds_order_history(tmp_path):
    mon = m.DeepSeekMonitor(write_config(tmp_path))
    mon._max_processed = 3
    for i in range(10):
        mon._mark_processed(f"c{i}")
        mon._mark_processed(f"c{i}")  # 重复标记不能让历史列表无限增长
    assert len(mon._processed_order) <= mon._max_processed
    assert len(mon.processed_conversations) <= mon._max_processed
    assert mon._processed_order == ["c7", "c8", "c9"]


def test_initial_large_baseline_stays_bounded(monkeypatch, tmp_path):
    """首轮基线条目也必须走有界 helper，两个结构都不得超出上限"""
    base = [(f"t{i}", f"c{i}") for i in range(10)]
    mon, _st = make_monitor(monkeypatch, write_config(tmp_path), [base, base])
    mon._max_processed = 3
    mon.run()
    assert len(mon.processed_conversations) <= 3
    assert len(mon._processed_order) <= 3
    assert set(mon._processed_order) == mon.processed_conversations


def test_ci_gates_do_not_suppress_failures():
    root = Path(__file__).resolve().parent.parent
    for name in ("python-ci.yml", "python-lint.yml"):
        text = (root / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "continue-on-error" not in text, f"{name} 不得让检查失败仍通过"
        assert "|| true" not in text, f"{name} 不得吞掉命令失败"


def test_docs_match_runtime_requirements():
    root = Path(__file__).resolve().parent.parent
    env = (root / "doc/02-环境要求.md").read_text(encoding="utf-8")
    assert "Python 3.10+" in env and "3.8+" not in env
    features = (root / "doc/01-功能特性.md").read_text(encoding="utf-8")
    assert "每 5 秒" in features and "每秒" not in features


# ---------------------------------------------------------------- 回复发送失败重试


def test_failed_reply_is_retried_instead_of_marked_processed(monkeypatch, tmp_path):
    """回复发送失败不能标记已处理；下一轮应重新处理并送达结果"""
    base = [("seed", "c0")]
    script = [base, base] + [[("seed", "c0"), ("@echo hi", "c1")]] * 3
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    attempts = {"n": 0}

    def flaky_send(_text):
        attempts["n"] += 1
        return attempts["n"] >= 2

    monkeypatch.setattr(mon, "_send_response", flaky_send)
    mon.run()
    assert st["executed"] == ["echo hi", "echo hi"], "发送失败后应重试处理"
    assert "c1" in mon.processed_conversations
    assert "c1" not in mon._pending_retry
    assert mon._send_retry_counts == {}


def test_reply_retry_gives_up_after_limit(monkeypatch, tmp_path):
    """持续发送失败时按上限止损，不能每轮无限重试"""
    base = [("seed", "c0")]
    script = [base, base] + [[("seed", "c0"), ("@echo hi", "c1")]] * 6
    mon, st = make_monitor(monkeypatch, write_config(tmp_path), script)
    monkeypatch.setattr(mon, "_send_response", lambda _text: False)
    mon.run()
    assert len(st["executed"]) == 3
    assert "c1" in mon.processed_conversations
    assert "c1" not in mon._pending_retry
