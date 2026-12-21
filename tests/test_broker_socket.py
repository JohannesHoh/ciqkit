"""The broker's control channel: privacy, singleton-ness and the accept loop.

This layer had no tests at all, which is uncomfortable for a channel the module
docstring calls a command channel -- a job submitted here can run a project's
build script and patch its source. `_bind_private` is the check SECURITY.md
points at, and nothing pinned its behaviour.

Two transports (see ciqkit.sim.transport): a unix socket where the platform
has one, and loopback TCP + a per-daemon token where it does not (Windows).
The live tests run over every transport the platform can host -- on POSIX
that includes TCP, forced with CIQSIM_TRANSPORT=tcp, so the Windows channel is
also exercised by the Linux and macOS CI jobs.

No simulator is involved: the broker is started, spoken to, and shut down
again. Only ops that never touch a SimSession are exercised.
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from ciqkit.sim import broker as broker_mod
from ciqkit.sim import protocol as proto
from ciqkit.sim import transport

def _own_trustees() -> set:
    """This user's SID and SYSTEM, as an SDDL string names them. SDDL writes
    well-known accounts by alias: the built-in Administrator (RID 500, which
    GitHub's Windows runners run as) appears as "LA", not as its SID."""
    from ciqkit import _winapi
    sid = _winapi.user_sid()
    return {sid, "SY"} | ({"LA"} if sid.endswith("-500") else set())


IS_WIN = sys.platform == "win32"
posix_only = pytest.mark.skipif(IS_WIN, reason="unix-socket specifics")
TRANSPORTS = ["tcp"] if not hasattr(socket, "AF_UNIX") else ["unix", "tcp"]


@pytest.fixture(params=TRANSPORTS)
def transport_kind(request, monkeypatch):
    if request.param == "tcp":
        monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    else:
        monkeypatch.delenv("CIQSIM_TRANSPORT", raising=False)
    return request.param


# --- _bind_private -----------------------------------------------------------

@posix_only
def test_binding_refuses_a_directory_other_users_can_reach(tmp_path):
    """The socket can start builds, so it must not sit somewhere shared.

    On Linux the socket file's own mode is historically ignored by connect(),
    which makes the containing directory the only thing actually protecting it.
    """
    d = tmp_path / "loose"
    d.mkdir(mode=0o755)
    with pytest.raises(RuntimeError, match="0700"):
        broker_mod._bind_private(str(d / "s.sock"))


@pytest.mark.skipif(not IS_WIN, reason="Windows ownership check")
def test_binding_refuses_a_directory_someone_else_owns(tmp_path, monkeypatch):
    """On Windows the token in the endpoint file IS the access control, so the
    directory holding it must be ours -- or the token is not a secret."""
    from ciqkit import _winapi
    monkeypatch.setattr(_winapi, "owned_by_me", lambda p: (False, "S-1-5-21-0-0-0-1002"))
    with pytest.raises(RuntimeError, match="refusing to listen"):
        broker_mod._bind_private(str(tmp_path / "d.endpoint"))


@posix_only
def test_a_bound_socket_is_private_to_its_owner(short_runtime_dir, monkeypatch):
    # short_runtime_dir, not tmp_path: pytest tmpdirs nest deep enough to blow
    # past the ~104-byte AF_UNIX path limit on macOS.
    monkeypatch.delenv("CIQSIM_TRANSPORT", raising=False)
    sock_path = os.path.join(short_runtime_dir, "s.sock")
    lst = broker_mod._bind_private(sock_path)
    try:
        mode = os.stat(sock_path).st_mode & 0o777
        assert mode == 0o600, f"socket is {oct(mode)}, not 0600"
    finally:
        lst.close()


def _read_json(path):
    # A with, not json.load(open(...)): on Windows a file still open here
    # cannot be deleted by the broker's shutdown.
    with open(path) as fh:
        return json.load(fh)


def _private_file(path):
    if not IS_WIN:
        return (os.stat(path).st_mode & 0o777) == 0o600
    from ciqkit import _winapi
    sddl = _winapi.dacl_sddl(path)
    trustees = set(re.findall(r"\([^;]*;[^;]*;[^;]*;[^;]*;[^;]*;([^)]*)\)", sddl))
    return trustees <= _own_trustees()


def test_a_tcp_endpoint_carries_a_fresh_token_and_is_private(short_runtime_dir,
                                                             monkeypatch):
    monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    from ciqkit import paths
    paths._ensure_private(short_runtime_dir)
    ep = os.path.join(short_runtime_dir, "a.endpoint")
    first = broker_mod._bind_private(ep)
    try:
        info = _read_json(ep)
        assert info["host"] == "127.0.0.1", "must never listen beyond loopback"
        assert len(info["token"]) >= 32
        assert _private_file(ep), "the token file is readable by other users"
        tok1 = info["token"]
    finally:
        first.close()
    assert not os.path.exists(ep), "a stopped broker left its endpoint behind"
    second = broker_mod._bind_private(ep)
    try:
        assert _read_json(ep)["token"] != tok1, \
            "a token that survives restarts is a token a stale file can replay"
    finally:
        second.close()


# --- daemon singleton --------------------------------------------------------

def test_only_one_daemon_can_hold_the_singleton_lock(tmp_path):
    """Replaces a probe-then-unlink dance that could unlink a LIVE socket.

    A daemon that had bound but not yet listen()ed refuses connections, so a
    second daemon starting in that window read the socket as stale and removed
    it -- ending with two brokers on one simulator.
    """
    sock_path = str(tmp_path / "d.sock")
    fd = broker_mod._acquire_singleton_lock(sock_path)
    assert fd is not None
    try:
        assert broker_mod._acquire_singleton_lock(sock_path) is None
    finally:
        os.close(fd)
    # Released with the fd -- the kernel does that, so nothing goes stale.
    fd2 = broker_mod._acquire_singleton_lock(sock_path)
    assert fd2 is not None
    os.close(fd2)


# --- the live accept loop ----------------------------------------------------

def _start(sock_path, deadline_s=10.0):
    """Start serve() and return once it has ANSWERED a ping.

    The endpoint file is not readiness: the unix socket exists from bind(),
    before listen(), and the TCP endpoint file may be written before the accept
    loop runs -- a test connecting in that window got ConnectionRefusedError.
    """
    th = threading.Thread(target=broker_mod.serve, args=(sock_path,), daemon=True)
    th.start()
    end = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < end:
        if not th.is_alive():
            pytest.fail(f"serve() exited during startup (last error: {last!r})")
        try:
            if _rpc(sock_path, {"op": proto.Op.PING}, timeout=2.0)["ok"] is True:
                break
        except (OSError, ValueError, TypeError, KeyError) as e:   # not up yet / half-written file
            last = e
        time.sleep(0.05)
    else:
        pytest.fail(f"the broker never answered on its endpoint: {last!r}")
    _wait_for_free_slots()
    return th


def _wait_for_free_slots(deadline_s=5.0):
    """Wait until the readiness ping's handler has given its connection slot
    back, so a test that fills the slots on purpose starts from all free."""
    slots, n = broker_mod._CONN_SLOTS, broker_mod.MAX_CONNS
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        got = 0
        while got < n and slots.acquire(blocking=False):
            got += 1
        for _ in range(got):
            slots.release()
        if got == n:
            return
        time.sleep(0.02)
    pytest.fail("the readiness ping's connection slot was never released")


@pytest.fixture
def running_broker(short_runtime_dir, transport_kind, monkeypatch):
    """A real serve() on a real control channel, torn down after the test."""
    monkeypatch.setattr(broker_mod, "leaselib", None)
    sock_path = os.path.join(short_runtime_dir, "t.sock")
    th = _start(sock_path)
    yield sock_path
    try:
        _rpc(sock_path, {"op": proto.Op.SHUTDOWN})
    except OSError:
        pass
    th.join(timeout=10)


def _rpc(sock_path, req, timeout=10.0):
    s = transport.connect(sock_path, timeout=timeout)
    try:
        s.sendall(proto.dumps(req))
        line = s.makefile("rb").readline()
        return proto.loads(line) if line else None
    finally:
        s.close()


def test_the_broker_answers_over_its_channel(running_broker):
    r = _rpc(running_broker, {"op": proto.Op.PING})
    assert r["ok"] is True and r["pid"] == os.getpid()


def test_a_malformed_request_gets_an_error_not_a_dropped_connection(running_broker):
    """`_handle_conn` used to be `except Exception: pass`, so a bug in it
    produced a daemon that answered nothing and looked merely quiet."""
    s = transport.connect(running_broker, timeout=10)
    try:
        s.sendall(b"this is not json\n")
        line = s.makefile("rb").readline()
        assert line, "the connection was dropped instead of answered"
        r = proto.loads(line)
        assert r["ok"] is False and r["code"] == proto.E_BAD_REQUEST, r
    finally:
        s.close()


def test_an_unknown_op_is_reported_rather_than_ignored(running_broker):
    r = _rpc(running_broker, {"op": "wat"})
    assert r["ok"] is False and "wat" in r["error"]
    assert r["code"] == proto.E_BAD_REQUEST


@pytest.mark.parametrize("req", [
    [1, 2],                                                    # not an object
    {"op": proto.Op.WAIT},                                     # no job_id
    {"op": proto.Op.WAIT, "job_id": 5},                        # job_id not a string
    {"op": proto.Op.WAIT, "job_id": "j", "timeout_s": "soon"},
    {"op": proto.Op.BUMP},
    {"op": proto.Op.CANCEL, "job_id": None},
    {"op": proto.Op.SUBMIT},                                   # no job
    {"op": proto.Op.SUBMIT, "job": "not a dict"},
])
def test_a_malformed_request_says_what_is_wrong(running_broker, req):
    """Not the text of the KeyError/AttributeError the missing field raised
    deep inside the handler, which named nothing the caller could fix."""
    s = transport.connect(running_broker, timeout=10)
    try:
        s.sendall(json.dumps(req).encode() + b"\n")
        line = s.makefile("rb").readline()
    finally:
        s.close()
    r = proto.loads(line)
    assert r["ok"] is False and r["error"].startswith("bad request: "), r
    assert r["code"] == proto.E_BAD_REQUEST


def test_an_overlong_request_line_is_refused_and_the_broker_lives_on(running_broker):
    """`for line in f` would buffer a newline-less stream without bound."""
    s = transport.connect(running_broker, timeout=10)
    blob = b"x" * (2 * broker_mod.MAX_LINE) + b"\n"

    def send():
        try:
            s.sendall(blob)
        except OSError:
            pass   # the broker may hang up before taking the whole line
    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        line = s.makefile("rb").readline()
    finally:
        sender.join(timeout=10)
        s.close()
    r = proto.loads(line)
    assert r["ok"] is False and r["error"].startswith("bad request: "), r
    assert r["code"] == proto.E_BAD_REQUEST
    assert _rpc(running_broker, {"op": proto.Op.PING})["ok"] is True



# --- error codes on the wire ---------------------------------------------------
# Front-ends branch on `code`; `error` is human text and free to change.

@pytest.mark.parametrize("req,code", [
    ({"op": proto.Op.SUBMIT, "job": {"app": "a", "chunks": []}}, proto.E_INVALID),
    ({"op": proto.Op.WAIT, "job_id": "nope", "timeout_s": 0}, proto.E_NO_SUCH_JOB),
    ({"op": proto.Op.BUMP, "job_id": "nope"}, proto.E_NO_SUCH_JOB),
    ({"op": proto.Op.CANCEL, "job_id": "nope"}, proto.E_NO_SUCH_JOB),
    ({"op": "wat"}, proto.E_BAD_REQUEST),
    ({"op": proto.Op.WAIT}, proto.E_BAD_REQUEST),
])
def test_every_error_reply_carries_a_code(running_broker, req, code):
    r = _rpc(running_broker, req)
    assert r["ok"] is False and r["code"] == code, r
    assert isinstance(r["error"], str) and r["error"]
    assert proto.error_code(r) == code


class _NoSession:
    current = None


def _job():
    from ciqkit.sim import jobs
    return jobs.make_job(app="a", device="venu3", chunks=jobs.op_chunks([]))


def test_the_job_level_codes():
    """Codes that need a job in the table or a stopping broker, straight from
    the handler (no scheduler runs, so nothing touches a simulator)."""
    b = broker_mod.Broker(session=_NoSession())
    job = _job()
    assert b.handle({"op": proto.Op.SUBMIT, "job": job.to_dict()})["ok"] is True
    dup = b.handle({"op": proto.Op.SUBMIT, "job": job.to_dict()})
    assert dup["code"] == proto.E_INVALID and "already exists" in dup["error"]
    bad_prio = b.handle({"op": proto.Op.BUMP, "job_id": job.id, "priority": "high"})
    assert bad_prio["ok"] is False and bad_prio["code"] == proto.E_INVALID
    timeout = b.handle({"op": proto.Op.WAIT, "job_id": job.id, "timeout_s": 0})
    assert timeout["code"] == proto.E_WAIT_TIMEOUT and timeout["error"] == "wait timeout"
    assert timeout["job"]["id"] == job.id            # the reply still carries the job
    b._stop = True
    late = b.handle({"op": proto.Op.SUBMIT, "job": _job().to_dict()})
    assert late == {"ok": False, "error": proto.ERR_SHUTTING_DOWN,
                    "code": proto.E_SHUTTING_DOWN}


def test_a_handler_crash_is_an_internal_error(monkeypatch):
    b = broker_mod.Broker(session=_NoSession())

    def boom(req, **_k):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(b, "handle", boom)
    a, z = socket.socketpair()
    try:
        monkeypatch.setattr(broker_mod, "_CONN_SLOTS", threading.BoundedSemaphore(1))
        broker_mod._CONN_SLOTS.acquire()
        th = threading.Thread(target=broker_mod._handle_conn, args=(b, z), daemon=True)
        th.start()
        a.sendall(proto.dumps({"op": proto.Op.PING}))
        r = proto.loads(a.makefile("rb").readline())
        assert r == {"ok": False, "error": "kaboom", "code": proto.E_INTERNAL}
    finally:
        a.close()
        th.join(timeout=5)


@pytest.mark.parametrize("reply,code", [
    ({"ok": False, "error": "no such job"}, proto.E_NO_SUCH_JOB),
    ({"ok": False, "error": "wait timeout", "job": {}}, proto.E_WAIT_TIMEOUT),
    ({"ok": False, "error": proto.ERR_SHUTTING_DOWN}, proto.E_SHUTTING_DOWN),
    ({"ok": False, "error": "bad request: x"}, proto.E_BAD_REQUEST),
    ({"ok": False, "error": "unknown op wat"}, proto.E_BAD_REQUEST),
    ({"ok": False, "error": "invalid job: x"}, proto.E_INVALID),
    ({"ok": False, "error": "unauthorized"}, proto.E_UNAUTHORIZED),
    ({"ok": False, "error": "broker is out of connection slots; retry shortly"},
     proto.E_BUSY),
    ({"ok": False, "error": "a job with id x already exists"}, proto.E_INTERNAL),
    ({"ok": False, "job": {"state": "failed"}}, None),     # a failed job, not an error
    ({"ok": True}, None),
])
def test_a_reply_without_a_code_is_read_from_its_text(reply, code):
    """A broker from before codes still has to be understood."""
    assert proto.error_code(reply) == code


def test_a_second_daemon_on_the_same_socket_exits(running_broker, capsys):
    broker_mod.serve(running_broker)      # returns immediately
    assert "already listening" in capsys.readouterr().err


# --- TCP: the token is the access control -----------------------------------

def _raw_tcp(endpoint):
    info = _read_json(endpoint)
    s = socket.create_connection((info["host"], info["port"]), timeout=10)
    return s, info


@pytest.mark.parametrize("first_line", [
    b'{"auth": "0000000000000000000000000000000000000000000000000000000000000000"}\n',
    b'{"op": "shutdown"}\n',                               # an op, no token at all
    b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",          # a web page's blind POST
])
def test_an_unauthenticated_tcp_peer_runs_nothing(short_runtime_dir, monkeypatch,
                                                  first_line):
    """Any local account -- and any web page, via the browser -- can reach a
    loopback port. None of them can read the token, so none of them may
    submit, cancel or shut down anything."""
    monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    monkeypatch.setattr(broker_mod, "leaselib", None)
    ep = os.path.join(short_runtime_dir, "auth.sock")
    th = _start(ep)
    try:
        s, _info = _raw_tcp(ep)
        try:
            s.sendall(first_line + proto.dumps({"op": proto.Op.SHUTDOWN}))
            reply = s.makefile("rb").readline()
            assert proto.loads(reply) == {"ok": False, "error": "unauthorized",
                                          "code": proto.E_UNAUTHORIZED}
        finally:
            s.close()
        # Still alive and still serving the real client.
        assert _rpc(ep, {"op": proto.Op.PING})["ok"] is True
    finally:
        _rpc(ep, {"op": proto.Op.SHUTDOWN})
        th.join(timeout=10)


def test_a_tcp_peer_trickling_its_auth_line_loses_its_slot(short_runtime_dir, monkeypatch):
    """The auth deadline is total, not per recv: a peer sending a byte now and
    then must not keep a handler slot (MAX_CONNS of them lock everyone out)."""
    monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    monkeypatch.setattr(broker_mod, "leaselib", None)
    monkeypatch.setattr(transport, "AUTH_DEADLINE_S", 0.6)
    ep = os.path.join(short_runtime_dir, "trickle.sock")
    th = _start(ep)
    try:
        s, _info = _raw_tcp(ep)
        try:
            t0 = time.monotonic()
            dropped = False
            while time.monotonic() - t0 < 5:      # one byte every 0.2 s, never a newline
                try:
                    s.sendall(b"{")
                    s.settimeout(0.2)
                    if s.recv(4096) == b"":
                        dropped = True
                        break
                except TimeoutError:
                    continue
                except OSError:
                    dropped = True
                    break
                else:
                    dropped = True          # it answered "unauthorized": also dropped
                    break
            assert dropped and time.monotonic() - t0 < 3
        finally:
            s.close()
        assert _rpc(ep, {"op": proto.Op.PING})["ok"] is True
    finally:
        _rpc(ep, {"op": proto.Op.SHUTDOWN})
        th.join(timeout=10)


def test_a_stale_endpoint_reads_as_not_running(short_runtime_dir, monkeypatch):
    """A broker that died hard leaves its endpoint file. The client must map
    that to "not running" (ConnectionRefused), never hang or misreport."""
    monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    ep = os.path.join(short_runtime_dir, "stale.endpoint")
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()                                  # nothing listens there now
    with open(ep, "w") as fh:
        json.dump({"host": "127.0.0.1", "port": port, "token": "x" * 64}, fh)
    with pytest.raises(ConnectionRefusedError):
        transport.connect(ep, timeout=5)
    with pytest.raises(FileNotFoundError):
        transport.connect(ep + ".missing", timeout=5)


@pytest.fixture
def tcp_broker(short_runtime_dir, monkeypatch):
    """A real serve() on the TCP transport, torn down after the test."""
    monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    monkeypatch.setattr(broker_mod, "leaselib", None)
    ep = os.path.join(short_runtime_dir, "tcp.endpoint")
    th = _start(ep)
    yield ep
    try:
        _rpc(ep, {"op": proto.Op.SHUTDOWN})
    except OSError:
        pass
    th.join(timeout=10)


@pytest.mark.parametrize("first_line", [
    '{"auth": "\u00fc"}\n'.encode("utf-8"),               # raw non-ASCII
    b'{"auth": "\\u00e9\\u00e9"}\n',                        # escaped non-ASCII
    b'{"auth": "\\ud800"}\n',                               # a lone surrogate
    b'{"auth": 5}\n',
    b'["auth"]\n',
    b'\xff\xfe\n',                                          # not UTF-8 at all
])
def test_a_token_of_the_wrong_shape_is_unauthorized_not_a_traceback(tcp_broker,
                                                                    first_line):
    """compare_digest raises TypeError on a str with non-ASCII in it; that
    escaped the auth check as a traceback and a dropped connection."""
    s, _info = _raw_tcp(tcp_broker)
    try:
        s.sendall(first_line)
        assert proto.loads(s.makefile("rb").readline()) == {
            "ok": False, "error": "unauthorized", "code": proto.E_UNAUTHORIZED}
    finally:
        s.close()


def test_a_peer_dripping_its_auth_line_is_cut_off_at_the_deadline(tcp_broker,
                                                                  monkeypatch):
    """The 10 s used to be a timeout per recv, so one byte every few seconds
    held the connection -- and a handler slot -- for as long as the peer liked.
    It is one deadline for the whole line now."""
    import select
    monkeypatch.setattr(transport, "AUTH_DEADLINE_S", 1.0)
    s, _info = _raw_tcp(tcp_broker)
    drip = iter(b'{"auth": "' + b"0" * 64 + b'"}\n')
    t0 = time.monotonic()
    try:
        # Each byte comes well inside any per-read timeout (0.2 s < 1 s), and
        # the whole line would take ~15 s.
        while not select.select([s], [], [], 0.2)[0]:
            assert time.monotonic() - t0 < 3, "the dripping peer was never cut off"
            s.sendall(bytes([next(drip)]))
        reply = s.makefile("rb").readline()
        elapsed = time.monotonic() - t0
    finally:
        s.close()
    assert proto.loads(reply) == {"ok": False, "error": "unauthorized",
                                  "code": proto.E_UNAUTHORIZED}
    assert 0.9 <= elapsed < 2.5


def test_unauthenticated_connections_cannot_starve_the_owner(tcp_broker, monkeypatch):
    """Anyone local can open connections to a loopback port. Parked ones must
    neither use up the handler slots nor fill the pre-auth pool so that the
    owner's client -- which shows its token at once -- cannot get in."""
    monkeypatch.setattr(transport, "PREAUTH_MAX", 4)
    monkeypatch.setattr(broker_mod, "MAX_CONNS", 2)
    monkeypatch.setattr(broker_mod, "_CONN_SLOTS", threading.BoundedSemaphore(2))
    parked = []
    try:
        for _ in range(10):         # more than both the pool and the slots
            s, _info = _raw_tcp(tcp_broker)
            s.sendall(b'{"auth": "')                # and never finishes
            parked.append(s)
        time.sleep(0.3)             # let the accept loop take them all
        for _ in range(3):          # more than MAX_CONNS, one after another
            assert _rpc(tcp_broker, {"op": proto.Op.PING})["ok"] is True
        # The pool evicted the oldest: shut down, not left to idle.
        parked[0].settimeout(5)
        try:
            assert parked[0].recv(64) == b""
        except ConnectionResetError:
            pass                    # Windows answers a shutdown with a reset
    finally:
        for s in parked:
            s.close()


def test_a_flood_of_bad_tokens_is_not_answered_past_the_refusal_bound(tcp_broker,
                                                                      monkeypatch):
    """A refused connection lingers up to half a second after it left the
    pre-auth pool; unbounded, a flood of them ran the daemon out of fds."""
    monkeypatch.setattr(broker_mod, "_REFUSE_SLOTS", threading.BoundedSemaphore(1))
    assert broker_mod._REFUSE_SLOTS.acquire(blocking=False)     # none left
    s, _info = _raw_tcp(tcp_broker)
    try:
        s.sendall(b"POST / HTTP/1.1\r\n\r\n")
        s.settimeout(5)
        try:
            assert s.recv(64) == b""        # closed, not answered
        except ConnectionResetError:
            pass                            # Windows
    finally:
        s.close()
    assert _rpc(tcp_broker, {"op": proto.Op.PING})["ok"] is True


def test_accept_running_out_of_fds_does_not_stop_the_broker(tcp_broker, monkeypatch):
    """EMFILE from accept() used to propagate out of serve() and end the daemon
    with jobs in flight."""
    import errno
    real = socket.socket.accept
    left = [1]

    def flaky(self):
        if left[0] > 0 and self.type == socket.SOCK_STREAM and self.getsockname()[1] == port:
            left[0] -= 1
            raise OSError(errno.EMFILE, "Too many open files")
        return real(self)

    port = _read_json(tcp_broker)["port"]
    monkeypatch.setattr(socket.socket, "accept", flaky)
    # The accept loop wakes at least every second.
    assert _rpc(tcp_broker, {"op": proto.Op.PING}, timeout=15)["ok"] is True
    assert left[0] == 0


def test_an_oversized_request_line_is_refused(running_broker, monkeypatch):
    """A request line is read no further than the cap, then answered and
    closed: an unbounded readline buffered whatever a client sent."""
    monkeypatch.setattr(broker_mod, "MAX_LINE", 1024)
    s = transport.connect(running_broker, timeout=10)
    try:
        s.sendall(b'{"op": "ping", "pad": "' + b"a" * 4096 + b'"}\n')
        f = s.makefile("rb")
        r = proto.loads(f.readline())
        assert r["ok"] is False and "1024 bytes" in r["error"]
        assert f.readline() == b""                  # and the connection closed
    except ConnectionResetError:
        pytest.fail("the refusal was lost to a reset")
    finally:
        s.close()
    assert _rpc(running_broker, {"op": proto.Op.PING})["ok"] is True


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_a_stale_endpoint_never_hands_its_token_to_a_squatter(short_runtime_dir,
                                                              monkeypatch):
    """A broker killed hard leaves its endpoint file; by the time a client
    reads it another account may be listening on that port. The token would
    gain it nothing against the next broker, but it could pose as one -- so
    the client checks the writer is alive (and, on Windows, owns the port)
    before it sends anything."""
    monkeypatch.setenv("CIQSIM_TRANSPORT", "tcp")
    squatter = socket.socket()
    squatter.bind(("127.0.0.1", 0))
    squatter.listen(4)
    squatter.settimeout(0.3)
    port = squatter.getsockname()[1]
    ep = os.path.join(short_runtime_dir, "squat.endpoint")

    def endpoint(pid):
        with open(ep, "w") as fh:
            json.dump({"host": "127.0.0.1", "port": port, "token": "t" * 64,
                       "pid": pid}, fh)

    def squatter_got_a_connection():
        try:
            c, _ = squatter.accept()
        except TimeoutError:
            return False
        c.close()
        return True

    try:
        endpoint(_dead_pid())
        with pytest.raises(ConnectionRefusedError):
            transport.connect(ep, timeout=5)
        assert not squatter_got_a_connection()

        # Alive, but (as Windows' port table can tell) not the one listening.
        endpoint(os.getpid())
        monkeypatch.setattr(transport, "_tcp_listeners",
                            lambda: [(port, os.getpid() + 1, "127.0.0.1")])
        with pytest.raises(ConnectionRefusedError):
            transport.connect(ep, timeout=5)
        assert not squatter_got_a_connection()

        # The table naming the writer as the listener: connect goes ahead.
        monkeypatch.setattr(transport, "_tcp_listeners",
                            lambda: [(port, os.getpid(), "127.0.0.1")])
        transport.connect(ep, timeout=5).close()
        assert squatter_got_a_connection()
    finally:
        squatter.close()


def test_connections_beyond_the_cap_are_turned_away_not_queued_forever(
        short_runtime_dir, transport_kind, monkeypatch):
    """One thread per connection, each living as long as its client. Unbounded,
    a client in a reconnect loop could pile threads up until the process died.
    """
    monkeypatch.setattr(broker_mod, "leaselib", None)
    monkeypatch.setattr(broker_mod, "MAX_CONNS", 2)
    monkeypatch.setattr(broker_mod, "_CONN_SLOTS", threading.BoundedSemaphore(2))
    sock_path = os.path.join(short_runtime_dir, "cap.sock")
    th = _start(sock_path)

    held = []
    try:
        for _ in range(2):                      # fill both slots, keep them open
            c = transport.connect(sock_path, timeout=10)
            c.sendall(proto.dumps({"op": proto.Op.PING}))
            assert proto.loads(c.makefile("rb").readline())["ok"] is True
            held.append(c)
        r = _rpc(sock_path, {"op": proto.Op.PING})
        assert r["ok"] is False and "connection slots" in r["error"]
        assert r["code"] == proto.E_BUSY
    finally:
        for c in held:
            c.close()
        time.sleep(0.3)
        try:
            _rpc(sock_path, {"op": proto.Op.SHUTDOWN})
        except OSError:
            pass
        th.join(timeout=10)


# --- startup and signals ------------------------------------------------------

@posix_only
def test_serve_refuses_a_loose_directory_before_touching_it(tmp_path):
    """The privacy check used to run only at bind time -- after the lock file
    had been created and a stale socket unlinked in that same directory."""
    d = tmp_path / "loose"
    d.mkdir(mode=0o755)
    with pytest.raises(RuntimeError, match="0700"):
        broker_mod.serve(str(d / "s.sock"))
    assert list(d.iterdir()) == [], "serve() wrote into the directory it refused"


@posix_only
def test_sigterm_stops_the_broker_through_the_orderly_path(short_runtime_dir):
    """SIGTERM used to tear down on the main thread and os._exit on the spot:
    seeds restored under a worker still in the session, every WAIT dropped, the
    socket file left behind. Now it takes the same path as SHUTDOWN."""
    sock_path = os.path.join(short_runtime_dir, "sig.sock")
    env = dict(os.environ, CIQSIM_SOCK=sock_path, XDG_RUNTIME_DIR=short_runtime_dir)
    p = subprocess.Popen([sys.executable, "-m", "ciqkit.sim.broker"], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(200):
            if os.path.exists(sock_path):
                break
            time.sleep(0.05)
        else:
            pytest.fail("the broker never created its socket")
        assert _rpc(sock_path, {"op": proto.Op.PING})["ok"] is True
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=15) == 0
        assert b"[ciqsimd] stopped" in p.stderr.read(), \
            "the broker exited without running its orderly shutdown"
        assert not os.path.exists(sock_path), "the socket file was left behind"
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
