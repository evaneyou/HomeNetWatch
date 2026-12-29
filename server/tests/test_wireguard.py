import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app import wireguard_tunnel
from app.config import get_settings

from app.wireguard_tunnel import (
    latest_handshakes,
    new_preshared_key,
    read_preshared_key,
    remove_preshared_key,
    rewrite_peers,
)


class _FakeSession:
    def __init__(self, monitors):
        self._monitors = monitors

    def scalars(self, _query):
        return SimpleNamespace(all=lambda: self._monitors)


def test_preshared_key_file_is_private_and_removable(state_dir):
    monitor_id = uuid.uuid4()
    key = new_preshared_key(monitor_id)
    path = state_dir / "psk" / f"{monitor_id}.key"
    assert path.is_file()
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert read_preshared_key(monitor_id) == key
    remove_preshared_key(monitor_id)
    assert not path.exists()


def test_peer_file_carries_the_preshared_key(state_dir):
    enrolled = SimpleNamespace(
        id=uuid.uuid4(), wg_public_key="A" * 43 + "=", wg_address="10.7.0.5", identity_public_key="I" * 43 + "="
    )
    missing_key = SimpleNamespace(
        id=uuid.uuid4(), wg_public_key="B" * 43 + "=", wg_address="10.7.0.6", identity_public_key="J" * 43 + "="
    )
    legacy = SimpleNamespace(id=uuid.uuid4(), wg_public_key="C" * 43 + "=", wg_address="10.7.0.7", identity_public_key=None)
    preshared = new_preshared_key(enrolled.id)
    rewrite_peers(_FakeSession([enrolled, missing_key, legacy]))
    peers = (state_dir / "peers.conf").read_text()
    assert f"PresharedKey = {preshared}" in peers
    assert "AllowedIPs = 10.7.0.5/32" in peers
    assert "10.7.0.6" not in peers
    assert "AllowedIPs = 10.7.0.7/32" in peers
    assert os.stat(state_dir / "peers.conf").st_mode & 0o777 == 0o600


def test_handshake_file_skips_peers_that_never_connected(state_dir):
    now = int(time.time())
    (state_dir / "handshakes").write_text(f"AAA=\t{now}\nBBB=\t0\nnot a line\n")
    seen = latest_handshakes()
    assert set(seen) == {"AAA="}
    assert int(seen["AAA="].timestamp()) == now


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_receiver_keys_are_left_readable_by_its_group_only(tmp_path, monkeypatch):
    # The API is not root: it hands the receiver its keys by group (0440, directory 0750), never by chown.
    monkeypatch.setattr(get_settings(), "rtnp_state_dir", str(tmp_path))
    # In production the API is a member of the receiver's group (65532); here, use a group the test runs in.
    monkeypatch.setattr(wireguard_tunnel, "RTNP_GID", os.getgid())
    wireguard_tunnel._publish_srtp_key(b"k" * wireguard_tunnel.SRTP_KEY_LEN)
    wireguard_tunnel._publish_srtp_key(b"j" * wireguard_tunnel.SRTP_KEY_LEN)
    assert os.stat(tmp_path / "keys").st_mode & 0o777 == 0o750
    assert os.stat(tmp_path / "keys" / "shared").st_mode & 0o777 == 0o440
    assert os.stat(tmp_path / "keys" / "shared").st_gid == os.getgid()
    assert (tmp_path / "keys" / "shared").read_bytes() == b"j" * wireguard_tunnel.SRTP_KEY_LEN


def _run_together(work, threads=8, rounds=40):
    """Call work from several threads at the same moment, many times over. An error in any of them is raised here."""
    barrier = threading.Barrier(threads)

    def one(_index):
        barrier.wait(timeout=30)
        return work()

    with ThreadPoolExecutor(threads) as pool:
        return [value for _ in range(rounds) for value in pool.map(one, range(threads))]


def test_overlapping_writes_of_one_file_do_not_fail(tmp_path):
    target = tmp_path / "key"
    _run_together(lambda: wireguard_tunnel._write_bytes(target, b"k" * 64))
    assert target.read_bytes() == b"k" * 64
    assert os.stat(target).st_mode & 0o777 == 0o600
    assert [item.name for item in tmp_path.iterdir()] == ["key"]


def test_agents_asking_together_get_one_srtp_key(state_dir, tmp_path, monkeypatch):
    receiver = tmp_path / "receiver"
    receiver.mkdir()
    monkeypatch.setattr(get_settings(), "rtnp_state_dir", str(receiver))
    monkeypatch.setattr(wireguard_tunnel, "RTNP_GID", os.getgid())
    keys = _run_together(lambda: wireguard_tunnel.ensure_srtp_key(uuid.uuid4()))
    assert len(set(keys)) == 1
    assert [item.name for item in (receiver / "keys").iterdir()] == ["shared"]
    assert (receiver / "keys" / "shared").read_bytes() == keys[0]
