"""局域网发现：广播询问、主电脑应答、授权之后单向发一次码。

这几条是安全边界，不是便利功能：同网段任何人都能广播，所以应答里只要混进
配对码，等于把 9.7 GB 模型和整个音色库对全楼开放。
"""
from __future__ import annotations

import socket
import threading
import time

import pytest

from voice_workbench.handoff import discovery


@pytest.fixture
def free_port(monkeypatch):
    """发现端口是固定的，本机真在分发时测试会收到它的应答。

    所以这里换到一个临时端口：测试之间互不打扰，也不碰用户正在跑的那份。
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setattr(discovery, "PORT", port)
    return port


def test_registry_hands_the_code_out_only_once():
    registry = discovery.PairRegistry()
    registry.register("tok-1", "192.168.1.9")
    assert registry.state("tok-1") == "pending"
    assert registry.take("tok-1", "CODE1234") == "", "没批准之前不能发码"

    assert registry.approve("tok-1")
    assert registry.take("tok-1", "CODE1234") == "CODE1234"
    assert registry.take("tok-1", "CODE1234") == "", "配对码只能交出去一次"


def test_registry_reports_and_drops_pending_requests():
    registry = discovery.PairRegistry()
    registry.register("tok-1", "192.168.1.9")
    registry.register("tok-2", "192.168.1.10")
    assert {item["address"] for item in registry.pending()} == {"192.168.1.9", "192.168.1.10"}

    registry.approve("tok-1")
    assert [item["token"] for item in registry.pending()] == ["tok-2"], "批准后不该再出现在待办里"

    assert registry.deny("tok-2")
    assert registry.pending() == []
    # 拒绝要留个记号：从端下一轮轮询才知道「被拒了」，而不是傻等到超时。
    assert registry.state("tok-2") == "denied"


def test_foreign_udp_messages_are_ignored():
    assert discovery._parse(b"not json") is None
    assert discovery._parse(b'{"kind":"who"}') is None, "别的程序发的包不该被当成询问"
    assert discovery._parse(discovery._payload("who", token="t"))["token"] == "t"


def test_responder_answers_without_leaking_the_code(free_port):
    registry = discovery.PairRegistry()
    responder = discovery.Responder(
        lambda: {"port": 8765, "name": "主电脑", "files": 3, "bytes": 100},
        registry, lambda: "CODE1234")
    if not responder.start():
        pytest.skip(f"发现端口被占用：{responder.error}")

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.settimeout(3)
    try:
        probe.sendto(discovery._payload("who", token="tok-1"), ("127.0.0.1", discovery.PORT))
        answer = discovery._parse(probe.recvfrom(4096)[0])
        assert answer["kind"] == "here" and answer["port"] == 8765
        assert "code" not in answer, "广播应答里绝不能带配对码"
        assert registry.state("tok-1") == "pending"

        probe.sendto(discovery._payload("pair", token="tok-1"), ("127.0.0.1", discovery.PORT))
        assert discovery._parse(probe.recvfrom(4096)[0])["code"] == ""

        registry.approve("tok-1")
        probe.sendto(discovery._payload("pair", token="tok-1"), ("127.0.0.1", discovery.PORT))
        assert discovery._parse(probe.recvfrom(4096)[0])["code"] == "CODE1234"

        probe.sendto(discovery._payload("pair", token="tok-1"), ("127.0.0.1", discovery.PORT))
        assert discovery._parse(probe.recvfrom(4096)[0])["code"] == "", "再次询问不该重复发码"
    finally:
        probe.close()
        responder.stop()


def test_responder_stays_silent_until_the_handoff_is_ready(free_port):
    """beacon 返回 None 表示还没准备好：这时连登记都不该发生。"""
    registry = discovery.PairRegistry()
    responder = discovery.Responder(lambda: None, registry, lambda: "CODE1234")
    if not responder.start():
        pytest.skip(f"发现端口被占用：{responder.error}")

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.settimeout(1.0)
    try:
        probe.sendto(discovery._payload("who", token="tok-1"), ("127.0.0.1", discovery.PORT))
        with pytest.raises(socket.timeout):
            probe.recvfrom(4096)
        assert registry.pending() == []
    finally:
        probe.close()
        responder.stop()


class _FlakySocket:
    """按剧本抛错的假套接字：第一次 recvfrom 就像 Windows 那样抛 10054。"""

    def __init__(self, script):
        self.script = list(script)
        self.sent = []

    def recvfrom(self, size):
        if not self.script:
            raise socket.timeout()
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def sendto(self, data, address):
        self.sent.append((data, address))

    def close(self):
        pass


def test_responder_survives_a_udp_reset(free_port):
    """ICMP port unreachable 引起的复位不能让应答线程退出。

    真机上就是这么坏的：端口还 bind 着、界面写着「已就绪」，但再也不应答，
    另一台电脑于是永远找不到这台「正在分发」的机器。
    """
    registry = discovery.PairRegistry()
    responder = discovery.Responder(
        lambda: {"port": 8765, "name": "主电脑", "files": 0, "bytes": 0},
        registry, lambda: "CODE1234")
    fake = _FlakySocket([
        ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"),
        (discovery._payload("who", token="tok-reset"), ("192.168.31.9", 5555)),
    ])
    responder.socket, responder.running = fake, True
    responder.thread = threading.Thread(target=responder._serve, daemon=True)
    responder.thread.start()
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not fake.sent:
            time.sleep(0.02)
        assert fake.sent, "复位之后必须继续应答"
        answer = discovery._parse(fake.sent[0][0])
        assert answer["kind"] == "here"
        assert registry.state("tok-reset") == "pending", "复位之后的询问也要照常登记"
    finally:
        responder.running = False
        responder.thread.join(timeout=2)


def test_responder_binds_again_after_its_thread_died(free_port):
    responder = discovery.Responder(lambda: None, discovery.PairRegistry(), lambda: "CODE1234")
    if not responder.start():
        pytest.skip(f"发现端口被占用：{responder.error}")
    responder.stop()

    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    responder.thread, responder.running = dead, True
    assert not responder.alive
    assert responder.start(), "线程死了要能重新绑上端口"
    try:
        assert responder.alive
    finally:
        responder.stop()


def test_broadcast_targets_skip_tunnels(monkeypatch):
    """装了 Clash 这类 TUN 之后，全局广播会从 198.18.0.1 出去：
    对端收不到，回包的源地址还变成 TUN 地址，连上去就是死路。"""
    monkeypatch.setattr(discovery, "local_networks", lambda: [
        ("192.168.31.57", "255.255.255.0"),
        ("198.18.0.1", "255.255.255.252"),
        ("169.254.184.42", "255.255.0.0"),
        ("10.8.0.6", "255.255.255.255"),
    ])
    assert discovery.broadcast_targets() == ["192.168.31.255", "255.255.255.255"]


def test_preference_prefers_the_local_subnet():
    nets = [("192.168.31.57", "255.255.255.0")]
    same = discovery.preference("192.168.31.9", nets)
    elsewhere = discovery.preference("62.106.75.243", nets)
    tunnel = discovery.preference("198.18.0.1", nets)
    assert same > elsewhere > tunnel


def test_responder_ignores_its_own_broadcast(free_port):
    """本机广播被 TUN 绕回来时，源地址是本机的 198.18.0.1。

    以前这条会被当成「另一台电脑申请接入」：登记、弹窗、写着
    「198.18.0.1 申请接入」，点了「允许」也不可能有人接着往下走。
    现在认机器：同一台机器发出来的，一句「这是你自己」就够了。
    """
    registry = discovery.PairRegistry()
    responder = discovery.Responder(
        lambda: {"port": 8765, "name": "主电脑", "files": 0, "bytes": 0},
        registry, lambda: "CODE1234")
    fake = _FlakySocket([
        (discovery._payload("who", token="tok-self", host=discovery.machine_id(),
                            ips=["192.168.31.57"]), ("198.18.0.1", 5000)),
    ])
    responder.socket, responder.running = fake, True
    responder.thread = threading.Thread(target=responder._serve, daemon=True)
    responder.thread.start()
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not fake.sent:
            time.sleep(0.02)
        assert fake.sent, "自己的询问也要回一句，好让那边说人话"
        assert discovery._parse(fake.sent[0][0])["self"] is True
        assert registry.pending() == [], "自己的广播绝不能变成待批准的申请"
    finally:
        responder.running = False
        responder.thread.join(timeout=2)


def test_responder_dials_the_reported_address_behind_a_tunnel(free_port):
    """对方经过 TUN 转发时源地址会变成 198.18.0.1，那是本机地址。

    回包必须送到它自报的局域网地址，弹窗上也该写那个地址——不然用户看到的
    是一个自己都不认识的 198.18.0.1。
    """
    registry = discovery.PairRegistry()
    responder = discovery.Responder(
        lambda: {"port": 8765, "name": "主电脑", "files": 0, "bytes": 0},
        registry, lambda: "CODE1234")
    fake = _FlakySocket([
        (discovery._payload("who", token="tok-peer", host="other-machine",
                            name="STUDIO", ips=["192.168.31.47"]), ("198.18.0.1", 5100)),
    ])
    responder.socket, responder.running = fake, True
    responder.thread = threading.Thread(target=responder._serve, daemon=True)
    responder.thread.start()
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not fake.sent:
            time.sleep(0.02)
        assert fake.sent[0][1] == ("192.168.31.47", 5100)
        item = registry.pending()[0]
        assert item["address"] == "192.168.31.47"
        assert "STUDIO" in item["label"]
    finally:
        responder.running = False
        responder.thread.join(timeout=2)


def test_peer_of_gives_up_when_a_tunnel_packet_names_no_address():
    """既没有自报地址、源又是 TUN：只可能是本机自己绕回来的，回不去就别登记。"""
    assert discovery.peer_of({"ips": ["198.18.1.2", "169.254.3.4"]}, "198.18.0.1") == ("", "")
    assert discovery.peer_of({"ips": ["192.168.31.47"]}, "198.18.0.1") == (
        "192.168.31.47", "192.168.31.47")
    assert discovery.peer_of({"ips": ["192.168.31.47"]}, "192.168.31.47") == (
        "192.168.31.47", "192.168.31.47")


def test_repeated_requests_from_one_peer_collapse_into_one():
    """找不到主电脑时每秒重问一次，每次都带新令牌。

    以前会堆成「还有 6 个请求在排队」，而那边等的其实只有最后一次。
    """
    registry = discovery.PairRegistry()
    for index in range(5):
        registry.register(f"tok-{index}", "192.168.31.47", "192.168.31.47（STUDIO）")
    pending = registry.pending()
    assert [item["token"] for item in pending] == ["tok-4"]

    registry.register("tok-other", "192.168.31.9", "192.168.31.9")
    assert len(registry.pending()) == 2


def test_find_target_says_when_it_only_found_itself(monkeypatch):
    from voice_workbench.handoff import client

    monkeypatch.setattr(discovery, "announce",
                        lambda **kwargs: [{"host": "198.18.0.1", "port": 8765,
                                           "token": "t", "self": True}])
    with pytest.raises(client.HandoffError) as caught:
        client.find_target(deadline_seconds=0.1)
    assert "自己就在分发" in str(caught.value)


def test_loopback_interface_alias_is_not_advertised(monkeypatch):
    """回环网卡上的 /32 别名（例如 62.106.75.243）不能当成本机局域网地址。

    它不是 127. 开头，原来的前缀过滤拦不住；只能靠 GetIfEntry 的网卡类型
    （24 = Loopback）识别。否则手动地址和引导包里会混进一个对方永远连不上的
    IP，排查时会被误导。
    """
    rows = [
        ("192.168.31.57", "255.255.255.0", 11),
        ("62.106.75.243", "255.255.255.0", 1),
        ("127.0.0.1", "255.0.0.0", 1),
        ("198.18.0.1", "255.255.255.252", 20),
    ]
    monkeypatch.setattr(discovery, "_ip_rows", lambda: rows)
    monkeypatch.setattr(discovery, "_interface_type",
                        lambda index: 24 if index == 1 else 6)

    assert discovery.loopback_addresses() == {"62.106.75.243", "127.0.0.1"}
    assert discovery.usable_addresses() == ["192.168.31.57"]
    assert "62.106.75.243" in discovery.local_addresses(), "本机自检仍要包含它"
    targets = discovery.broadcast_targets()
    assert "62.106.75.255" not in targets, "不能向回环别名所在网段发定向广播"
    assert "192.168.31.255" in targets
    assert "255.255.255.255" in targets


def test_loopback_lookup_failure_keeps_the_address(monkeypatch):
    """查不到网卡类型时不能误杀：宁可多报一个地址，也不能让真实网卡消失。"""
    monkeypatch.setattr(discovery, "_ip_rows", lambda: [
        ("192.168.31.57", "255.255.255.0", 11),
        ("62.106.75.243", "255.255.255.255", 1),
    ])
    monkeypatch.setattr(discovery, "_interface_type", lambda _index: 0)
    assert discovery.loopback_addresses() == set()
    assert discovery.usable_addresses() == ["192.168.31.57", "62.106.75.243"]
