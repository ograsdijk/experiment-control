
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Callable, Mapping, Protocol

import zmq

from .manager_client_helper import ManagerClientHelper
from .process_base import ManagedProcessBase
from ..capabilities import capabilities_payload, method
from ..manager_client import ManagerClient
from ..utils.command_interceptors import (
    apply_command_interceptor_chain,
    parse_allow_when_unavailable,
)
from ..utils.manager_network import resolve_tcp_endpoint
from ..utils.zmq_helpers import json_dumps, poll_and_drain, safe_json_loads

Json = dict[str, Any]


class _WorkerLike(Protocol):
    def submit(self, task: object) -> bool: ...

    def queue_depth(self) -> int | None: ...

    def queue_max(self) -> int: ...

    def is_alive(self) -> bool: ...

    def audit_stats(self) -> Json | None: ...


_ALLOWED_PROCESS_STATES = {"STARTING", "RUNNING", "STOPPING"}

# After a mirrored peer host fails to resolve, skip re-running getaddrinfo for
# this long so a persistently-bad host doesn't add a multi-second DNS probe to
# every command (the lookup runs on this worker thread, never the heartbeat /
# shared I/O thread, so it can't starve heartbeats — this only bounds latency).
_MIRRORED_RESOLVE_BACKOFF_S = 5.0

# Soft cap on the number of cached interceptor DEALER sockets per
# _DeviceWorker. Each entry is one open ZMQ socket; without a cap, a
# router that sees many distinct interceptor process_ids over its
# lifetime (e.g. restarts that change the endpoint each time) leaks
# sockets indefinitely. 64 is well above the realistic per-router
# interceptor count and small enough that eviction stays bounded.
_PROCESS_SOCKS_MAX = 64


def _safe_json(value: Any, *, max_len: int = 4000) -> str:
    try:
        text = json.dumps(value)
    except Exception:
        text = str(value)
    if len(text) > max_len:
        return text[:max_len] + "...(truncated)"
    return text


def _drain_stale_replies(sock: zmq.Socket) -> None:
    """Drop any buffered replies left behind by previous timed-out calls.

    DEALER sockets don't auto-correlate. If a prior interceptor call
    raised zmq.Again before recv but the handler's reply arrived later,
    the reply sits in the socket's recv buffer; the next send/recv pair
    would pick it up and mis-attribute it to the new request. Drain
    before sending so the recv loop sees only fresh replies.
    """
    while True:
        try:
            if not sock.poll(0, zmq.POLLIN):
                break
            _ = sock.recv(zmq.NOBLOCK)
        except zmq.Again:
            break
        except Exception:
            break


def _is_zmq_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, zmq.Again):
        return True
    if isinstance(exc, zmq.ZMQError):
        try:
            return int(getattr(exc, "errno", -1)) == int(zmq.EAGAIN)
        except Exception:
            return False
    return False


def _device_rpc_exception_error(
    exc: BaseException,
    *,
    timeout_ms: int,
    device_id: str,
    action: str,
) -> Json:
    if _is_zmq_timeout_error(exc):
        return {
            "code": "device_rpc_timeout",
            "message": f"device RPC timed out after {int(timeout_ms)} ms",
            "device_id": device_id,
            "action": action,
            "timeout_ms": int(timeout_ms),
            "transient": True,
            "retryable": True,
        }
    message = str(exc).strip() or exc.__class__.__name__
    return {
        "code": "device_rpc_failed",
        "message": message,
        "device_id": device_id,
        "action": action,
    }


@dataclass(frozen=True)
class CommandInterceptorRoute:
    process_id: str
    device_id: str
    action: str
    order: int
    # Commands that run although the interceptor is dead or does not answer.
    allow_when_unavailable: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class _DeviceTask:
    identity: bytes
    request: Json
    device_id: str
    action: str
    params: Json
    request_id: Any | None
    caller_process_id: str | None
    source_kind: str | None
    source_id: str | None
    device_endpoint: str | None
    device_state: str | None
    chain: list[CommandInterceptorRoute]
    interceptor_endpoints: dict[str, str | None]
    interceptor_states: dict[str, str | None]
    inflight_reserved: bool = False


@dataclass(frozen=True)
class _ProcessTask:
    identity: bytes
    process_id: str
    request: Json
    endpoint: str | None
    action: str
    params: Json
    request_id: Any | None
    caller_process_id: str | None
    source_kind: str | None
    source_id: str | None
    process_state: str | None
    inflight_reserved: bool = False


@dataclass(frozen=True)
class _ManagerTask:
    identity: bytes
    request: Json
    inflight_reserved: bool = False


@dataclass(frozen=True)
class MirroredRoute:
    local_id: str
    peer_id: str
    remote_device_id: str
    peer_router_rpc: str
    rpc_timeout_ms: int
    allow_device_actions: tuple[str, ...]
    deny_device_actions: tuple[str, ...]
    allow_lifecycle_ops: bool
    allow_admin_ops: bool
    origin_instance_id: str

    def allows_device_action(self, action: str) -> bool:
        text = str(action or "").strip()
        if not text:
            return False
        for pattern in self.deny_device_actions:
            if fnmatchcase(text, pattern):
                return False
        for pattern in self.allow_device_actions:
            if fnmatchcase(text, pattern):
                return True
        return False


@dataclass(frozen=True)
class _MirroredTask:
    identity: bytes
    request: Json
    route: MirroredRoute
    inflight_reserved: bool = False


@dataclass(frozen=True)
class _ReplyItem:
    identity: bytes
    response: Json
    inflight_reserved: bool = False
    request_id: Any = None


def _inject_request_id(resp: Json, request_id: Any) -> Json:
    # Echo the caller's request_id back onto the reply so a pipelined
    # client (gateway's RouterRpcClient) can correlate response to
    # request. Only injects when the response doesn't already carry a
    # non-None id, so routes that supply their own keep control while
    # an explicit ``{"request_id": None, ...}`` from a handler still
    # gets overwritten (otherwise the gateway would silently drop the
    # reply via `pending.pop(None, None)`).
    if (
        not isinstance(resp, dict)
        or request_id is None
        or resp.get("request_id") is not None
    ):
        return resp
    out = dict(resp)
    out["request_id"] = request_id
    return out


# Bound on the number of un-published audit events buffered per worker
# (see _AsyncEventPublisher). One event is produced per command, so this
# is only ever reached when the Manager loop stalls long enough for
# thousands of commands to complete against it — a pathological state in
# which dropping best-effort observability is far preferable to applying
# backpressure to the command path.
_AUDIT_QUEUE_MAX = 8192

# Cooldown before retrying a failed audit-client build (see
# _AsyncEventPublisher._ensure_manager). A transient error at build time
# must not permanently disable audit, but retrying on every event would
# hammer a genuinely-broken endpoint.
_AUDIT_CLIENT_RETRY_S = 5.0


class _AsyncEventPublisher:
    """Publishes audit/journal events on a dedicated background thread.

    Previously each worker published its ``manager.command`` audit event
    with a blocking DEALER round-trip to the Manager on the command's
    reply path. When the Manager main loop stalled (auto-reconnect,
    federation, startup, journal hiccups) that round-trip blocked up to
    the RPC timeout, delaying *every* device/process command reply and the
    worker's next dequeue — a global coupling of command latency to
    Manager-loop health through what is only observability.

    Audit delivery is moved off the critical path here: callers hand off
    ``(topic, payload)`` via a bounded, non-blocking queue and this owned
    thread performs the blocking publish. The wrapped ``ManagerClient`` is
    built and used solely on this thread (ZMQ sockets are not
    thread-safe); a build failure is retried with a cooldown rather than
    permanently disabling audit. On sustained Manager backpressure the
    queue saturates and the newest events are dropped; the command path
    never blocks. Loss is observable via the ``dropped`` / ``publish_errors``
    / ``client_error`` counters (surfaced through the worker health
    snapshot), not silent. ``publish`` stamps a capture-time ``ts`` when the
    caller did not, so delivery latency does not distort event times.
    """

    def __init__(
        self,
        *,
        client_factory: Callable[[], ManagerClient],
        name: str,
        maxsize: int = _AUDIT_QUEUE_MAX,
    ) -> None:
        self._client_factory = client_factory
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(maxsize)))
        # Observability counters (read by _BaseWorker.audit_stats). Plain
        # int += is safe: publish() has a single producer (the worker
        # thread) and the _run counters are touched only by the publisher
        # thread.
        self.dropped = 0  # events dropped: queue overflow or no client
        self.publish_errors = 0  # publish_event raised (Manager unreachable)
        self.client_error = False  # last audit-client build failed
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def publish(self, topic: str, payload: Json) -> None:
        # Non-blocking, best-effort. A stalled Manager can never apply
        # backpressure to the command path: on overflow we drop the new
        # event and count it rather than block the caller.
        if "ts" not in payload:
            # Stamp capture time here so a delivery delayed by a stalled
            # Manager does not get a delivery-time timestamp. Callers that
            # already set ts (e.g. manager.command payloads) skip the copy.
            payload = {
                **payload,
                "ts": {"t_wall": time.time(), "t_mono": time.monotonic()},
            }
        try:
            self._queue.put_nowait((topic, payload))
        except queue.Full:
            self.dropped += 1

    def _ensure_manager(
        self, manager: ManagerClient | None, next_build_at: float
    ) -> tuple[ManagerClient | None, float]:
        if manager is not None:
            return manager, next_build_at
        now = time.monotonic()
        if now < next_build_at:
            return None, next_build_at
        try:
            built = self._client_factory()
            self.client_error = False
            return built, next_build_at
        except Exception:
            # Transient build failure (ctx/endpoint not ready). Surface it
            # and retry after a cooldown instead of disabling audit for the
            # worker's whole lifetime.
            self.client_error = True
            return None, now + _AUDIT_CLIENT_RETRY_S

    def _run(self) -> None:
        manager: ManagerClient | None = None
        next_build_at = 0.0
        try:
            while True:
                item = self._queue.get()
                if item is None:  # shutdown sentinel
                    break
                manager, next_build_at = self._ensure_manager(manager, next_build_at)
                if manager is None:
                    # No client yet (build failed, in cooldown). Count the
                    # discard so the gap is visible rather than silent.
                    self.dropped += 1
                    continue
                topic, payload = item
                try:
                    manager.publish_event(
                        topic=topic,
                        payload=payload,
                        include_process_id=False,
                        include_ts=True,
                    )
                except Exception:
                    self.publish_errors += 1
        finally:
            if manager is not None:
                try:
                    manager.close()
                except Exception:
                    pass

    def close(self, *, timeout_s: float = 2.0) -> None:
        # Enqueue the shutdown sentinel; the thread drains events already
        # queued (best-effort) then closes the client. A blocking put with a
        # deadline lands the sentinel without discarding a real event (the
        # drain thread frees a slot as it consumes) yet stays bounded if the
        # Manager is unreachable — the thread is a daemon, so any residual is
        # abandoned at exit.
        deadline = time.monotonic() + timeout_s
        try:
            self._queue.put(None, timeout=timeout_s)
        except queue.Full:
            pass
        remaining = max(0.0, deadline - time.monotonic())
        self._thread.join(timeout=remaining)


class _BaseWorker(threading.Thread):
    def __init__(
        self,
        *,
        name: str,
        ctx: zmq.Context,
        reply_queue: queue.Queue,
        queue_max: int,
        doorbell_endpoint: str | None = None,
    ) -> None:
        super().__init__(name=name, daemon=True)
        self._ctx = ctx
        self._reply_queue = reply_queue
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(queue_max)))
        self._stop_evt = threading.Event()
        # Set by workers that emit audit events; None for workers that
        # don't (mirrored/manager forwarders). See _AsyncEventPublisher.
        self._publisher: _AsyncEventPublisher | None = None
        # inproc PUSH doorbell to the router poll loop (F2). Built lazily
        # on this worker's own thread the first time we enqueue a reply,
        # because ZMQ sockets are not thread-safe. None disables the
        # wake-up (the router still drains replies every poll cycle).
        self._doorbell_endpoint = doorbell_endpoint
        self._doorbell: zmq.Socket | None = None

    def _start_event_publisher(
        self, client_factory: Callable[[], ManagerClient], *, name: str
    ) -> None:
        self._publisher = _AsyncEventPublisher(
            client_factory=client_factory, name=name
        )

    def _publish_event(self, topic: str, payload: Json) -> None:
        pub = self._publisher
        if pub is None:
            return
        pub.publish(topic, payload)

    def audit_stats(self) -> Json | None:
        # Audit-publisher loss counters for the worker health snapshot;
        # None for workers that don't emit audit events. See
        # _AsyncEventPublisher.
        pub = self._publisher
        if pub is None:
            return None
        return {
            "dropped": pub.dropped,
            "publish_errors": pub.publish_errors,
            "client_error": pub.client_error,
        }

    def _stop_event_publisher(self) -> None:
        pub = self._publisher
        if pub is not None:
            pub.close()
            self._publisher = None

    def _ring_doorbell(self) -> None:
        # Wake the router poll loop so a just-enqueued reply is sent now
        # instead of at the next 50 ms poll expiry (F2). Best-effort: the
        # reply is already on _reply_queue and the router drains that queue
        # every loop, so a dropped/failed doorbell frame merely falls back
        # to the old poll-quantized latency — never a lost reply.
        endpoint = self._doorbell_endpoint
        if endpoint is None:
            return
        sock = self._doorbell
        if sock is None:
            # Lazy build on this worker thread (sockets are not thread-safe;
            # this one is created, used, and closed solely here).
            try:
                sock = self._ctx.socket(zmq.PUSH)
                sock.setsockopt(zmq.LINGER, 0)
                sock.connect(endpoint)
            except Exception:
                if sock is not None:
                    try:
                        sock.close(0)
                    except Exception:
                        pass
                self._doorbell = None
                return
            self._doorbell = sock
        try:
            sock.send(b"", zmq.NOBLOCK)
        except Exception:
            # Queue full (router hasn't drained yet) or transient error;
            # the router's per-loop drain will still pick the reply up.
            pass

    def _close_doorbell(self) -> None:
        sock = self._doorbell
        if sock is None:
            return
        try:
            sock.close(0)
        except Exception:
            pass
        self._doorbell = None

    def stop(self) -> None:
        self._stop_evt.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            # Queue is saturated but stop flag is set; worker exits after current task.
            pass

    def submit(self, task: object) -> bool:
        try:
            self._queue.put_nowait(task)
        except queue.Full:
            return False
        return True

    def queue_depth(self) -> int | None:
        try:
            return int(self._queue.qsize())
        except Exception:
            return None

    def queue_max(self) -> int:
        try:
            return int(self._queue.maxsize)
        except Exception:
            return 0

    def _enqueue_reply(
        self,
        *,
        identity: bytes,
        response: Json,
        inflight_reserved: bool,
        request_id: Any = None,
    ) -> None:
        self._reply_queue.put(
            _ReplyItem(
                identity=identity,
                response=response,
                inflight_reserved=bool(inflight_reserved),
                request_id=request_id,
            )
        )
        self._ring_doorbell()


class _ProcessWorker(_BaseWorker):
    def __init__(
        self,
        *,
        process_id: str,
        ctx: zmq.Context,
        reply_queue: queue.Queue,
        manager_rpc: str,
        manager_pub: str,
        timeout_ms: int,
        queue_max: int,
        doorbell_endpoint: str | None = None,
    ) -> None:
        super().__init__(
            name=f"process-rpc-{process_id}",
            ctx=ctx,
            reply_queue=reply_queue,
            queue_max=queue_max,
            doorbell_endpoint=doorbell_endpoint,
        )
        self._process_id = process_id
        self._manager_rpc = manager_rpc
        self._manager_pub = manager_pub
        self._timeout_ms = int(timeout_ms)
        self._manager_helper = ManagerClientHelper(
            manager_rpc=manager_rpc,
            manager_pub=manager_pub,
            rpc_timeout_ms=self._timeout_ms,
        )
        self._sock: zmq.Socket | None = None
        self._endpoint: str | None = None

    def _close_sock(self) -> None:
        if self._sock is None:
            return
        try:
            self._sock.close(0)
        except Exception:
            pass
        self._sock = None
        self._endpoint = None

    def _drain_stale_replies(self) -> None:
        if self._sock is None:
            return
        while True:
            try:
                if not self._sock.poll(0, zmq.POLLIN):
                    break
                _ = self._sock.recv(zmq.NOBLOCK)
            except zmq.Again:
                break
            except Exception:
                break

    def _call(self, endpoint: str, request: Json) -> Json | None:
        if self._sock is None or endpoint != self._endpoint:
            self._close_sock()
            sock = self._ctx.socket(zmq.DEALER)
            sock.setsockopt(zmq.LINGER, 0)
            sock.connect(endpoint)
            self._sock = sock
            self._endpoint = endpoint
        assert self._sock is not None
        self._sock.setsockopt(zmq.RCVTIMEO, self._timeout_ms)
        self._sock.setsockopt(zmq.SNDTIMEO, self._timeout_ms)
        expected_request_id = request.get("request_id")
        deadline = time.monotonic() + (self._timeout_ms / 1000.0)
        try:
            # Clear any late replies from previous timed-out calls on this socket.
            self._drain_stale_replies()
            self._sock.send(json_dumps(request))
            while True:
                remaining_ms = int(max(1.0, (deadline - time.monotonic()) * 1000.0))
                if remaining_ms <= 0:
                    raise zmq.Again()
                if not self._sock.poll(remaining_ms, zmq.POLLIN):
                    raise zmq.Again()
                raw = self._sock.recv()
                resp = safe_json_loads(raw)
                if not isinstance(resp, dict):
                    continue
                if expected_request_id is not None and resp.get("request_id") != expected_request_id:
                    # Late/stale reply from an older request; keep waiting.
                    continue
                return resp
        except Exception:
            # Reset the socket to avoid request/response desync after timeout/errors.
            self._close_sock()
            return None

    def _make_manager_client(self) -> ManagerClient:
        return self._manager_helper.init_client(
            ctx=self._ctx,
            process_id=self._process_id,
            subscribe_telemetry=False,
        )

    def _publish_process_command(self, task: _ProcessTask, response: Json) -> None:
        error_obj = response.get("error")
        error_code = (
            str(error_obj.get("code", "")).strip()
            if isinstance(error_obj, dict)
            else ""
        )
        if (
            task.action == "process.capabilities"
            and str(task.process_state or "").strip().upper() == "STARTING"
            and error_code in {"process_rpc_not_ready", "process_starting"}
        ):
            return
        status = response.get("status")
        ok = response.get("ok")
        if status in {"OK", "ERROR"}:
            ok = status == "OK"
        payload: Json = {
            "version": 1,
            "device_id": f"process:{task.process_id}",
            "process_id": task.process_id,
            "action": task.action,
            "params_json": _safe_json(task.params),
            "ok": ok,
            "status": status,
            "error": response.get("error"),
            "result_json": _safe_json(response.get("result")),
            "request_id": task.request_id,
            "caller_process_id": task.caller_process_id,
            "source_kind": task.source_kind,
            "source_id": task.source_id,
            "is_remote_target": False,
            "ts": {"t_wall": time.time(), "t_mono": time.monotonic()},
        }
        self._publish_event("manager.command", payload)

    def run(self) -> None:
        self._start_event_publisher(
            self._make_manager_client, name=f"audit-process-{self._process_id}"
        )
        # try/finally so an unexpected error in the loop still tears down the
        # publisher thread + its ManagerClient socket; the worker is recreated
        # on death (_ensure_process_worker), so a leak here would accumulate.
        try:
            while not self._stop_evt.is_set():
                task = self._queue.get()
                if task is None:
                    break
                if not isinstance(task, _ProcessTask):
                    continue
                if not task.endpoint:
                    if (
                        task.action == "process.capabilities"
                        and str(task.process_state or "").strip().upper() == "STARTING"
                    ):
                        resp = {
                            "ok": False,
                            "error": {
                                "code": "process_starting",
                                "message": "process is starting; RPC endpoint not advertised yet",
                                "retry_after_ms": 500,
                            },
                        }
                    else:
                        resp = {"ok": False, "error": {"code": "process_rpc_not_ready"}}
                    self._publish_process_command(task, resp)
                    self._enqueue_reply(
                        identity=task.identity,
                        response=resp,
                        inflight_reserved=task.inflight_reserved,
                        request_id=task.request_id,
                    )
                    continue
                call_resp = self._call(task.endpoint, task.request)
                if call_resp is None:
                    call_resp = {"ok": False, "error": "timeout"}
                self._publish_process_command(task, call_resp)
                self._enqueue_reply(
                    identity=task.identity,
                    response=call_resp,
                    inflight_reserved=task.inflight_reserved,
                    request_id=task.request_id,
                )
        finally:
            self._stop_event_publisher()
            self._close_sock()
            self._close_doorbell()

class _ManagerWorker(_BaseWorker):
    def __init__(
        self,
        *,
        ctx: zmq.Context,
        reply_queue: queue.Queue,
        manager_rpc: str,
        manager_pub: str,
        timeout_ms: int,
        queue_max: int,
        doorbell_endpoint: str | None = None,
    ) -> None:
        super().__init__(
            name="manager-rpc",
            ctx=ctx,
            reply_queue=reply_queue,
            queue_max=queue_max,
            doorbell_endpoint=doorbell_endpoint,
        )
        self._manager_rpc = manager_rpc
        self._manager_pub = manager_pub
        self._timeout_ms = int(timeout_ms)
        self._manager: ManagerClient | None = None

    def run(self) -> None:
        self._manager = ManagerClient(
            ctx=self._ctx,
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._timeout_ms,
            subscribe_telemetry=False,
        )
        try:
            while not self._stop_evt.is_set():
                task = self._queue.get()
                if task is None:
                    break
                if not isinstance(task, _ManagerTask):
                    continue
                resp = self._manager.call(task.request, timeout_ms=self._timeout_ms)
                if resp is None:
                    resp = {"ok": False, "error": "timeout"}
                self._enqueue_reply(
                    identity=task.identity,
                    response=resp,
                    inflight_reserved=task.inflight_reserved,
                    request_id=task.request.get("request_id") if isinstance(task.request, dict) else None,
                )
        finally:
            if self._manager is not None:
                self._manager.close()
            self._close_doorbell()


class _DeviceWorker(_BaseWorker):
    def __init__(
        self,
        *,
        device_id: str,
        ctx: zmq.Context,
        reply_queue: queue.Queue,
        manager_rpc: str,
        manager_pub: str,
        device_rpc_timeout_ms: int,
        interceptor_timeout_ms: int,
        queue_max: int,
        doorbell_endpoint: str | None = None,
    ) -> None:
        super().__init__(
            name=f"device-rpc-{device_id}",
            ctx=ctx,
            reply_queue=reply_queue,
            queue_max=queue_max,
            doorbell_endpoint=doorbell_endpoint,
        )
        self._device_id = device_id
        self._manager_rpc = manager_rpc
        self._manager_pub = manager_pub
        self._device_rpc_timeout_ms = int(device_rpc_timeout_ms)
        self._interceptor_timeout_ms = int(interceptor_timeout_ms)
        self._device_sock: zmq.Socket | None = None
        self._device_endpoint: str | None = None
        # OrderedDict so we can LRU-evict the oldest cached socket when
        # the table fills up (see _PROCESS_SOCKS_MAX). Each entry maps
        # process_id -> (endpoint, DEALER socket).
        self._process_socks: OrderedDict[
            str, tuple[str, zmq.Socket]
        ] = OrderedDict()
        # Per-interceptor-socket flag: set when an _call_interceptor
        # times out so the NEXT call for that process drains stale
        # replies pre-send. Healthy calls pay zero extra syscalls.
        # Pruned alongside _process_socks via _evict_process_sock.
        self._maybe_stale_interceptor_socks: dict[str, bool] = {}
        self._seq = 0

    def _close_device_sock(self) -> None:
        if self._device_sock is None:
            return
        try:
            self._device_sock.close(0)
        except Exception:
            pass
        self._device_sock = None
        self._device_endpoint = None

    def _get_device_sock(self, endpoint: str) -> zmq.Socket:
        if self._device_sock is None or endpoint != self._device_endpoint:
            self._close_device_sock()
            sock = self._ctx.socket(zmq.REQ)
            sock.setsockopt(zmq.LINGER, 0)
            sock.setsockopt(zmq.REQ_RELAXED, 1)
            sock.setsockopt(zmq.REQ_CORRELATE, 1)
            sock.connect(endpoint)
            self._device_sock = sock
            self._device_endpoint = endpoint
        assert self._device_sock is not None
        return self._device_sock

    def _get_process_sock(self, process_id: str, endpoint: str) -> zmq.Socket:
        entry = self._process_socks.get(process_id)
        if entry is not None and entry[0] == endpoint:
            # Cache hit: mark as MRU so an LRU eviction below picks the
            # truly oldest-used entry.
            self._process_socks.move_to_end(process_id)
            return entry[1]
        # Stale entry (endpoint changed because the interceptor process
        # restarted on a new ephemeral port) — close before replacing.
        # Replacing the socket also makes any prior "maybe stale reply"
        # tracking moot for this process_id.
        if entry is not None:
            try:
                entry[1].close(0)
            except Exception:
                pass
            self._process_socks.pop(process_id, None)
            self._maybe_stale_interceptor_socks.pop(process_id, None)
        # Cap the cache by evicting the least-recently-used entry
        # before inserting the new one. Without this, a router that
        # sees many distinct interceptor process_ids over its lifetime
        # leaks sockets indefinitely.
        while len(self._process_socks) >= _PROCESS_SOCKS_MAX:
            evicted_pid, (_evicted_ep, evicted_sock) = (
                self._process_socks.popitem(last=False)
            )
            try:
                evicted_sock.close(0)
            except Exception:
                pass
            self._maybe_stale_interceptor_socks.pop(evicted_pid, None)
        sock = self._ctx.socket(zmq.DEALER)
        sock.setsockopt(zmq.LINGER, 0)
        sock.connect(endpoint)
        self._process_socks[process_id] = (endpoint, sock)
        return sock

    def _make_manager_client(self) -> ManagerClient:
        return ManagerClient(
            ctx=self._ctx,
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._device_rpc_timeout_ms,
            subscribe_telemetry=False,
        )

    def _call_interceptor(
        self, *, process_id: str, endpoint: str, request: Json
    ) -> Json | None:
        sock = self._get_process_sock(process_id, endpoint)
        sock.setsockopt(zmq.RCVTIMEO, self._interceptor_timeout_ms)
        sock.setsockopt(zmq.SNDTIMEO, self._interceptor_timeout_ms)
        # The interceptor socket is a DEALER, so replies aren't
        # auto-correlated; a prior call that timed out can leave its
        # reply buffered to be mis-attributed to the next call. Stamp a
        # transport-level request_id (preserving any caller-supplied
        # one) so the recv loop can drop stale frames via mismatch. The
        # interceptor handler echoes request_id via
        # process_base._drain_rpc / rpc_ok / rpc_err, so well-formed
        # replies are matchable; the lenient match also lets through
        # process_base's bad_request reply ({"request_id": None, ...}).
        outbound = request
        if "request_id" not in request:
            outbound = dict(request)
            outbound["request_id"] = uuid.uuid4().hex
        expected_request_id = outbound.get("request_id")
        maybe_stale = self._maybe_stale_interceptor_socks.get(process_id, False)
        try:
            if maybe_stale:
                _drain_stale_replies(sock)
                self._maybe_stale_interceptor_socks[process_id] = False
            sock.send(json_dumps(outbound))
            deadline = time.monotonic() + (
                self._interceptor_timeout_ms / 1000.0
            )
            while True:
                remaining_ms = (deadline - time.monotonic()) * 1000.0
                if remaining_ms <= 0:
                    self._maybe_stale_interceptor_socks[process_id] = True
                    return None
                if not sock.poll(max(1, int(remaining_ms)), zmq.POLLIN):
                    continue
                raw = sock.recv(zmq.NOBLOCK)
                resp = safe_json_loads(raw)
                if not isinstance(resp, dict):
                    continue
                resp_rid = resp.get("request_id")
                if (
                    expected_request_id is not None
                    and resp_rid is not None
                    and resp_rid != expected_request_id
                ):
                    # Stale reply from a previous timed-out call (its
                    # send-time stamp doesn't match what we're waiting
                    # for); skip. Replies that don't carry request_id
                    # at all are passed through — process_base._drain_rpc
                    # emits {"request_id": None, ...} for malformed
                    # payloads and we should let those through too.
                    continue
                return resp
        except Exception:
            # Mark this sock as possibly carrying a stale reply so the
            # NEXT _call_interceptor for the same process drains it.
            self._maybe_stale_interceptor_socks[process_id] = True
            return None

    def _apply_command_interceptors(
        self, task: _DeviceTask
    ) -> tuple[bool, Json | None, Json | None]:
        def _is_route_available(process_id: str) -> bool:
            endpoint = task.interceptor_endpoints.get(process_id)
            state = task.interceptor_states.get(process_id)
            if not endpoint:
                return False
            return not state or state in _ALLOWED_PROCESS_STATES

        def _call(process_id: str, request: Json) -> tuple[str, Json | None, str | None]:
            endpoint = task.interceptor_endpoints.get(process_id)
            if not endpoint:
                return "unavailable", None, None
            resp = self._call_interceptor(
                process_id=process_id,
                endpoint=endpoint,
                request=request,
            )
            if resp is None:
                return "timeout", None, None
            return "ok", resp, None

        return apply_command_interceptor_chain(
            initial_command={
                "device_id": task.device_id,
                "action": task.action,
                "params": task.params,
            },
            chain=task.chain,
            request_id=task.request_id,
            caller_process_id=task.caller_process_id,
            is_route_available=_is_route_available,
            call_interceptor=_call,
            publish_event=self._publish_event,
            distinct_ok_false_message=False,
        )

    def _call_device(self, endpoint: str, action: str, params: Json) -> Json:
        sock = self._get_device_sock(endpoint)
        sock.setsockopt(zmq.RCVTIMEO, self._device_rpc_timeout_ms)
        sock.setsockopt(zmq.SNDTIMEO, self._device_rpc_timeout_ms)
        self._seq += 1
        envelope = {"id": self._seq, "action": action, "params": params}
        sock.send(json_dumps(envelope))
        raw = sock.recv()
        resp = safe_json_loads(raw)
        if not isinstance(resp, dict):
            raise RuntimeError("invalid device response")
        return resp

    @staticmethod
    def _device_endpoint_unavailable_error(task: _DeviceTask) -> Json:
        state = str(task.device_state or "").strip().upper()
        if state == "STARTING":
            return {
                "code": "device_starting",
                "message": "driver is starting; RPC endpoint is not ready",
                "state": state,
                "retry_after_ms": 250,
                "transient": True,
                "retryable": True,
            }
        if state == "STOPPING":
            return {
                "code": "device_stopping",
                "message": "driver is stopping; RPC endpoint is not available",
                "state": state,
                "retry_after_ms": 250,
                "transient": True,
                "retryable": True,
            }
        err: Json = {
            "code": "driver_not_running",
            "message": "driver is not running",
        }
        if state:
            err["state"] = state
        return err

    def run(self) -> None:
        self._start_event_publisher(
            self._make_manager_client, name=f"audit-device-{self._device_id}"
        )
        # try/finally so a loop exception still tears down the publisher
        # thread + its ManagerClient socket; the worker is recreated on
        # death (_ensure_device_worker), so a leak here would accumulate.
        try:
            self._run_loop()
        finally:
            self._stop_event_publisher()
            self._close_device_sock()
            for _endpoint, sock in self._process_socks.values():
                try:
                    sock.close(0)
                except Exception:
                    pass
            self._process_socks.clear()
            self._close_doorbell()

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            task = self._queue.get()
            if task is None:
                break
            if not isinstance(task, _DeviceTask):
                continue
            if not task.device_endpoint:
                resp = {
                    "ok": False,
                    "error": self._device_endpoint_unavailable_error(task),
                }
                self._enqueue_reply(
                    identity=task.identity,
                    response=resp,
                    inflight_reserved=task.inflight_reserved,
                    request_id=task.request_id,
                )
                continue
            ok, new_cmd, err = self._apply_command_interceptors(task)
            if not ok:
                resp = {"ok": False, "error": err}
                self._enqueue_reply(
                    identity=task.identity,
                    response=resp,
                    inflight_reserved=task.inflight_reserved,
                    request_id=task.request_id,
                )
                continue
            assert new_cmd is not None
            try:
                resp = self._call_device(
                    task.device_endpoint, task.action, new_cmd.get("params", task.params)
                )
                cmd_payload: Json = {
                    "version": 1,
                    "device_id": task.device_id,
                    "action": task.action,
                    "params_json": _safe_json(new_cmd.get("params", task.params)),
                    "ok": resp.get("status") == "OK" if "status" in resp else resp.get("ok"),
                    "status": resp.get("status"),
                    "error": resp.get("error"),
                    "result_json": _safe_json(resp.get("result")),
                    "request_id": task.request_id,
                    "caller_process_id": task.caller_process_id,
                    "source_kind": task.source_kind,
                    "source_id": task.source_id,
                    "is_remote_target": False,
                    "ts": {"t_wall": time.time(), "t_mono": time.monotonic()},
                }
                self._publish_event("manager.command", cmd_payload)
            except Exception as e:
                error_obj = _device_rpc_exception_error(
                    e,
                    timeout_ms=self._device_rpc_timeout_ms,
                    device_id=task.device_id,
                    action=task.action,
                )
                cmd_payload = {
                    "version": 1,
                    "device_id": task.device_id,
                    "action": task.action,
                    "params_json": _safe_json(new_cmd.get("params", task.params)),
                    "ok": False,
                    "status": None,
                    "error": error_obj,
                    "result_json": "",
                    "request_id": task.request_id,
                    "caller_process_id": task.caller_process_id,
                    "source_kind": task.source_kind,
                    "source_id": task.source_id,
                    "is_remote_target": False,
                    "ts": {"t_wall": time.time(), "t_mono": time.monotonic()},
                }
                self._publish_event("manager.command", cmd_payload)
                resp = {"ok": False, "error": error_obj}
            self._enqueue_reply(
                identity=task.identity,
                response=resp,
                inflight_reserved=task.inflight_reserved,
                request_id=task.request_id,
            )


class _MirroredDeviceWorker(_BaseWorker):
    def __init__(
        self,
        *,
        route: MirroredRoute,
        ctx: zmq.Context,
        reply_queue: queue.Queue,
        manager_rpc: str,
        manager_pub: str,
        manager_timeout_ms: int,
        queue_max: int,
        doorbell_endpoint: str | None = None,
    ) -> None:
        super().__init__(
            name=f"mirrored-rpc-{route.local_id}",
            ctx=ctx,
            reply_queue=reply_queue,
            queue_max=queue_max,
            doorbell_endpoint=doorbell_endpoint,
        )
        self._route = route
        self._manager_rpc = manager_rpc
        self._manager_pub = manager_pub
        self._manager_timeout_ms = int(manager_timeout_ms)
        self._manager: ManagerClient | None = None
        self._sock: zmq.Socket | None = None
        self._resolve_fail_until: float = 0.0

    def _ensure_sock(self) -> zmq.Socket:
        if self._sock is not None:
            return self._sock
        # Resolve the peer host to an IP HERE (on this worker thread) and
        # connect only to the IP. libzmq would otherwise resolve a hostname
        # synchronously on the shared context I/O thread that also drives this
        # process's heartbeat PUB; an unresolvable host (e.g. a placeholder)
        # would block that I/O thread and fail the device_router itself. A
        # short negative cache bounds repeated getaddrinfo on a bad host.
        now = time.monotonic()
        if now < self._resolve_fail_until:
            raise RuntimeError(
                f"peer host unresolvable: {self._route.peer_router_rpc}"
            )
        resolved = resolve_tcp_endpoint(self._route.peer_router_rpc)
        if resolved is None:
            self._resolve_fail_until = now + _MIRRORED_RESOLVE_BACKOFF_S
            raise RuntimeError(
                f"peer host unresolvable: {self._route.peer_router_rpc}"
            )
        self._resolve_fail_until = 0.0
        sock = self._ctx.socket(zmq.DEALER)
        sock.setsockopt(zmq.LINGER, 0)
        sock.setsockopt(zmq.RCVTIMEO, int(self._route.rpc_timeout_ms))
        sock.setsockopt(zmq.SNDTIMEO, int(self._route.rpc_timeout_ms))
        sock.connect(resolved)
        self._sock = sock
        return self._sock

    def _close_sock(self) -> None:
        if self._sock is None:
            return
        try:
            self._sock.close(0)
        except Exception:
            pass
        self._sock = None

    def _next_federation_meta(self, raw: object) -> Json:
        hop_count = 0
        origin_instance_id = self._route.origin_instance_id
        if isinstance(raw, dict):
            try:
                hop_count = int(raw.get("hop_count", 0))
            except Exception:
                hop_count = 0
            if isinstance(raw.get("origin_instance_id"), str) and str(
                raw.get("origin_instance_id")
            ).strip():
                origin_instance_id = str(raw.get("origin_instance_id")).strip()
        return {
            "origin_instance_id": origin_instance_id,
            "hop_count": hop_count + 1,
        }

    def _forward(self, task: _MirroredTask) -> Json:
        sock = self._ensure_sock()
        outbound = dict(task.request)
        outbound["device_id"] = task.route.remote_device_id
        outbound["federation"] = self._next_federation_meta(
            task.request.get("federation")
        )
        sock.send(json_dumps(outbound))
        raw = sock.recv()
        resp = safe_json_loads(raw)
        if not isinstance(resp, dict):
            raise RuntimeError("invalid mirrored device response")
        return resp

    def _maybe_cache_capabilities(self, task: _MirroredTask, response: Json) -> None:
        action = str(task.request.get("action", ""))
        if action != "capabilities":
            return
        if not bool(response.get("ok")):
            return
        result = response.get("result")
        if not isinstance(result, dict):
            return
        if self._manager is None:
            return
        try:
            self._manager.call(
                {
                    "type": "federation.capabilities.update",
                    "device_id": task.route.local_id,
                    "capabilities": result,
                },
                timeout_ms=self._manager_timeout_ms,
            )
        except Exception:
            pass

    def run(self) -> None:
        self._manager = ManagerClient(
            ctx=self._ctx,
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._manager_timeout_ms,
            subscribe_telemetry=False,
        )
        try:
            while not self._stop_evt.is_set():
                task = self._queue.get()
                if task is None:
                    break
                if not isinstance(task, _MirroredTask):
                    continue
                try:
                    resp = self._forward(task)
                except Exception as e:
                    self._close_sock()
                    resp = {"ok": False, "error": str(e)}
                # Enqueue the client reply BEFORE the capabilities cache: that
                # cache is a blocking manager RPC (self._manager.call) and must
                # not sit on the mirrored command's reply path (F3). It fires
                # only for 'capabilities' responses and swallows errors, so
                # deferring it past the reply is safe. (The worker's next
                # dequeue can still wait on it, but only for those rare
                # discovery responses, not per-command traffic.)
                self._enqueue_reply(
                    identity=task.identity,
                    response=resp,
                    inflight_reserved=task.inflight_reserved,
                    request_id=task.request.get("request_id") if isinstance(task.request, dict) else None,
                )
                if isinstance(resp, dict):
                    self._maybe_cache_capabilities(task, resp)
        finally:
            if self._manager is not None:
                self._manager.close()
            self._close_sock()
            self._close_doorbell()

class DeviceRouter(ManagedProcessBase):
    def __init__(
        self,
        *,
        external_rpc_bind: str,
        manager_rpc: str | None = None,
        manager_pub: str | None = None,
        device_rpc_timeout_ms: int = 1500,
        interceptor_rpc_timeout_ms: int = 500,
        manager_worker_queue_max: int = 8192,
        process_worker_queue_max: int = 8192,
        device_worker_queue_max: int = 16384,
        mirrored_worker_queue_max: int = 8192,
        reply_queue_max: int = 32768,
        inflight_max: int = 32768,
        federation_mirrors: list[Json] | None = None,
        origin_instance_id: str | None = None,
        process_id: str | None = None,
        heartbeat_endpoint: str | None = None,
        heartbeat_period_s: float = 1.0,
        ctx: zmq.Context | None = None,
    ) -> None:
        super().__init__(
            process_id=process_id,
            heartbeat_endpoint=heartbeat_endpoint,
            heartbeat_period_s=heartbeat_period_s,
            ctx=ctx,
        )
        self._external_rpc_bind = external_rpc_bind
        self._manager_rpc = manager_rpc or "tcp://127.0.0.1:6000"
        self._manager_pub = manager_pub or "tcp://127.0.0.1:6001"
        self._device_rpc_timeout_ms = int(device_rpc_timeout_ms)
        self._interceptor_rpc_timeout_ms = int(interceptor_rpc_timeout_ms)
        self._manager_worker_queue_max = max(1, int(manager_worker_queue_max))
        self._process_worker_queue_max = max(1, int(process_worker_queue_max))
        self._device_worker_queue_max = max(1, int(device_worker_queue_max))
        self._mirrored_worker_queue_max = max(1, int(mirrored_worker_queue_max))
        self._reply_queue_max = max(1, int(reply_queue_max))
        self._inflight_max = max(1, min(int(inflight_max), self._reply_queue_max))
        self._inflight_count = 0
        self._inflight_rejected = 0
        self._overload_rejected: dict[str, int] = {
            "inflight": 0,
            "manager_worker": 0,
            "process_worker": 0,
            "device_worker": 0,
            "mirrored_worker": 0,
        }
        self._origin_instance_id = (
            str(origin_instance_id or "").strip() or str(process_id or "unknown")
        )
        self._manager_helper = ManagerClientHelper(
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._device_rpc_timeout_ms,
        )

        self._external_rpc: zmq.Socket | None = None
        self._manager_sub: zmq.Socket | None = None
        self._manager: ManagerClient | None = None

        # inproc doorbell (F2): worker threads PUSH an empty frame here after
        # enqueuing a reply so the main poll loop wakes immediately instead of
        # waiting out its 50 ms timeout. Unique per instance so multiple
        # routers in one process/context don't share an endpoint. The PULL end
        # is bound on the main thread in run().
        self._reply_doorbell_endpoint = (
            f"inproc://router-reply-doorbell-{uuid.uuid4().hex}"
        )
        self._reply_doorbell: zmq.Socket | None = None

        self._device_endpoints: dict[str, str] = {}
        self._device_states: dict[str, str] = {}
        self._process_endpoints: dict[str, str] = {}
        self._process_states: dict[str, str] = {}

        self._route_lock = threading.Lock()
        self._routes: list[CommandInterceptorRoute] = []
        self._route_cache_max = 2048
        self._route_cache: dict[tuple[str, str], list[CommandInterceptorRoute]] = {}
        self._route_order = 0

        self._device_workers: dict[str, _DeviceWorker] = {}
        self._mirrored_routes: dict[str, MirroredRoute] = {}
        self._mirrored_workers: dict[str, _MirroredDeviceWorker] = {}
        self._process_workers: dict[str, _ProcessWorker] = {}
        self._manager_worker: _ManagerWorker | None = None
        self._reply_queue: queue.Queue[_ReplyItem] = queue.Queue(
            maxsize=self._reply_queue_max
        )
        self._load_federation_mirrors(federation_mirrors)

    def _close_external(self) -> None:
        if self._external_rpc is None:
            return
        try:
            self._external_rpc.close(0)
        except Exception:
            pass
        self._external_rpc = None

    def _close_manager_sub(self) -> None:
        if self._manager_sub is None:
            return
        try:
            self._manager_sub.close(0)
        except Exception:
            pass
        self._manager_sub = None

    def _close_reply_doorbell(self) -> None:
        if self._reply_doorbell is None:
            return
        try:
            self._reply_doorbell.close(0)
        except Exception:
            pass
        self._reply_doorbell = None

    def _drain_doorbell(self) -> None:
        # Consume the wake-up frames so the PULL socket stops reporting
        # POLLIN (otherwise the poll loop would spin). The frames are only
        # a signal; the actual replies are drained from _reply_queue by
        # _drain_replies. Doorbell frames coalesce naturally — one drain
        # clears however many workers rang while we were busy.
        sock = self._reply_doorbell
        if sock is None:
            return
        while True:
            try:
                sock.recv(zmq.NOBLOCK)
            except zmq.Again:
                break
            except Exception:
                break

    def close(self) -> None:
        for workers in (self._device_workers, self._mirrored_workers, self._process_workers):
            for worker in workers.values():
                worker.stop()
        if self._manager_worker is not None:
            self._manager_worker.stop()
        super().close()
        self._close_external()
        self._close_manager_sub()
        self._close_reply_doorbell()

    @staticmethod
    def _required_mirror_fields(item: Json) -> tuple[str, str, str, str]:
        fields = (
            str(item.get("local_id", "")).strip(),
            str(item.get("peer_id", "")).strip(),
            str(item.get("remote_device_id", "")).strip(),
            str(item.get("peer_router_rpc", "")).strip(),
        )
        if not all(fields):
            raise ValueError(
                "federation_mirrors entries require local_id, peer_id, "
                "remote_device_id, and peer_router_rpc"
            )
        return fields

    @staticmethod
    def _mirror_action_patterns(item: Json, key: str, default: list[str]) -> tuple[str, ...]:
        raw = item.get(key, default)
        if not isinstance(raw, list) or not all(
            isinstance(v, str) and str(v).strip() for v in raw
        ):
            raise TypeError(f"{key} must be a list[str]")
        return tuple(str(v).strip() for v in raw)

    def _load_federation_mirrors(self, items: list[Json] | None) -> None:
        if items is None:
            return
        if not isinstance(items, list):
            raise TypeError("federation_mirrors must be a list")
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise TypeError(f"federation_mirrors[{idx}] must be an object")
            local_id, peer_id, remote_device_id, peer_router_rpc = self._required_mirror_fields(item)
            if local_id in self._mirrored_routes:
                raise ValueError(f"duplicate mirrored route for {local_id!r}")
            self._mirrored_routes[local_id] = MirroredRoute(
                local_id=local_id,
                peer_id=peer_id,
                remote_device_id=remote_device_id,
                peer_router_rpc=peer_router_rpc,
                rpc_timeout_ms=int(item.get("rpc_timeout_ms", self._device_rpc_timeout_ms)),
                allow_device_actions=self._mirror_action_patterns(item, "allow_device_actions", ["*"]),
                deny_device_actions=self._mirror_action_patterns(item, "deny_device_actions", []),
                allow_lifecycle_ops=bool(item.get("allow_lifecycle_ops", False)),
                allow_admin_ops=bool(item.get("allow_admin_ops", False)),
                origin_instance_id=(
                    str(item.get("origin_instance_id", "")).strip()
                    or self._origin_instance_id
                ),
            )

    def _ensure_manager_worker(self) -> _ManagerWorker:
        if self._manager_worker is None or not self._manager_worker.is_alive():
            worker = _ManagerWorker(
                ctx=self._ctx,
                reply_queue=self._reply_queue,
                manager_rpc=self._manager_rpc,
                manager_pub=self._manager_pub,
                timeout_ms=self._device_rpc_timeout_ms,
                queue_max=self._manager_worker_queue_max,
                doorbell_endpoint=self._reply_doorbell_endpoint,
            )
            worker.start()
            self._manager_worker = worker
        return self._manager_worker

    def _ensure_device_worker(self, device_id: str) -> _DeviceWorker:
        worker = self._device_workers.get(device_id)
        if worker is None or not worker.is_alive():
            worker = _DeviceWorker(
                device_id=device_id,
                ctx=self._ctx,
                reply_queue=self._reply_queue,
                manager_rpc=self._manager_rpc,
                manager_pub=self._manager_pub,
                device_rpc_timeout_ms=self._device_rpc_timeout_ms,
                interceptor_timeout_ms=self._interceptor_rpc_timeout_ms,
                queue_max=self._device_worker_queue_max,
                doorbell_endpoint=self._reply_doorbell_endpoint,
            )
            worker.start()
            self._device_workers[device_id] = worker
        return worker

    def _ensure_mirrored_worker(self, device_id: str) -> _MirroredDeviceWorker:
        route = self._mirrored_routes[device_id]
        worker = self._mirrored_workers.get(device_id)
        if worker is None or not worker.is_alive():
            worker = _MirroredDeviceWorker(
                route=route,
                ctx=self._ctx,
                reply_queue=self._reply_queue,
                manager_rpc=self._manager_rpc,
                manager_pub=self._manager_pub,
                manager_timeout_ms=self._device_rpc_timeout_ms,
                queue_max=self._mirrored_worker_queue_max,
                doorbell_endpoint=self._reply_doorbell_endpoint,
            )
            worker.start()
            self._mirrored_workers[device_id] = worker
        return worker

    def _ensure_process_worker(self, process_id: str) -> _ProcessWorker:
        worker = self._process_workers.get(process_id)
        if worker is None or not worker.is_alive():
            worker = _ProcessWorker(
                process_id=process_id,
                ctx=self._ctx,
                reply_queue=self._reply_queue,
                manager_rpc=self._manager_rpc,
                manager_pub=self._manager_pub,
                timeout_ms=self._device_rpc_timeout_ms,
                queue_max=self._process_worker_queue_max,
                doorbell_endpoint=self._reply_doorbell_endpoint,
            )
            worker.start()
            self._process_workers[process_id] = worker
        return worker

    def _publish_manager_event(self, topic: str, payload: Json) -> None:
        if self._manager is None:
            return
        self._manager_helper.publish_event(
            self._manager,
            topic=topic,
            payload=payload,
            include_process_id=False,
            include_ts=True,
        )

    @staticmethod
    def _safe_queue_depth(q: queue.Queue | None) -> int | None:
        if q is None:
            return None
        try:
            return int(q.qsize())
        except Exception:
            return None

    def _reserve_inflight(self) -> bool:
        if self._inflight_count >= self._inflight_max:
            self._inflight_rejected += 1
            return False
        self._inflight_count += 1
        return True

    def _release_inflight(self) -> None:
        if self._inflight_count > 0:
            self._inflight_count -= 1

    @staticmethod
    def _worker_depth(worker: _WorkerLike | None) -> int | None:
        if worker is None:
            return None
        try:
            return worker.queue_depth()
        except Exception:
            return None

    @staticmethod
    def _worker_max(worker: _WorkerLike | None) -> int | None:
        if worker is None:
            return None
        try:
            return worker.queue_max()
        except Exception:
            return None

    def _overload_response(
        self,
        *,
        code: str,
        message: str,
        queue_depth: int | None = None,
        queue_max: int | None = None,
    ) -> Json:
        details: Json = {
            "inflight": int(self._inflight_count),
            "inflight_max": int(self._inflight_max),
            "retry_after_ms": 100,
        }
        if queue_depth is not None:
            details["queue_depth"] = int(queue_depth)
        if queue_max is not None:
            details["queue_max"] = int(queue_max)
        return {
            "ok": False,
            "error": {
                "code": code,
                "message": message,
                "details": details,
            },
        }

    def _reject_overload(
        self,
        identity: bytes,
        *,
        bucket: str,
        message: str,
        worker: _WorkerLike | None = None,
        request_id: Any = None,
    ) -> None:
        self._overload_rejected[bucket] = int(self._overload_rejected.get(bucket, 0)) + 1
        self._send_external_response(
            identity,
            self._overload_response(
                code="router_busy",
                message=message,
                queue_depth=self._worker_depth(worker),
                queue_max=self._worker_max(worker),
            ),
            request_id=request_id,
        )

    def _submit_with_inflight(
        self,
        identity: bytes,
        *,
        task_factory: Callable[[], object],
        worker_factory: Callable[[], _WorkerLike],
        bucket: str,
        queue_full_message: str,
        request_id: Any = None,
    ) -> None:
        if not self._reserve_inflight():
            self._reject_overload(
                identity,
                bucket="inflight",
                message="router inflight request limit reached",
                request_id=request_id,
            )
            return
        worker = worker_factory()
        if worker.submit(task_factory()):
            return
        self._release_inflight()
        self._reject_overload(
            identity,
            bucket=bucket,
            message=queue_full_message,
            worker=worker,
            request_id=request_id,
        )

    @staticmethod
    def _worker_snapshot(
        workers: Mapping[str, _WorkerLike], *, id_key: str
    ) -> tuple[list[Json], int]:
        rows: list[Json] = []
        total_depth = 0
        for item_id in sorted(workers):
            worker = workers[item_id]
            depth = worker.queue_depth()
            if depth is not None:
                total_depth += depth
            row: Json = {
                id_key: item_id,
                "queue_depth": depth,
                "queue_max": worker.queue_max(),
                "alive": bool(worker.is_alive()),
            }
            audit = worker.audit_stats()
            if audit is not None:
                row["audit"] = audit
            rows.append(row)
        return rows, total_depth

    def _manager_worker_snapshot(self) -> Json:
        if self._manager_worker is None:
            return {
                "queue_depth": None,
                "queue_max": int(self._manager_worker_queue_max),
                "alive": False,
            }
        return {
            "queue_depth": self._manager_worker.queue_depth(),
            "queue_max": self._manager_worker.queue_max(),
            "alive": bool(self._manager_worker.is_alive()),
        }

    def _worker_queue_depth_snapshot(self) -> Json:
        device_workers, total_device_queue_depth = self._worker_snapshot(
            self._device_workers, id_key="device_id"
        )
        process_workers, total_process_queue_depth = self._worker_snapshot(
            self._process_workers, id_key="process_id"
        )
        mirrored_workers, total_mirrored_queue_depth = self._worker_snapshot(
            self._mirrored_workers, id_key="device_id"
        )
        return {
            "reply_queue_depth": self._safe_queue_depth(self._reply_queue),
            "reply_queue_max": int(self._reply_queue_max),
            "manager_worker": self._manager_worker_snapshot(),
            "device_workers": device_workers,
            "process_workers": process_workers,
            "mirrored_workers": mirrored_workers,
            "overload_rejected": dict(self._overload_rejected),
            "totals": {
                "device_worker_count": int(len(device_workers)),
                "process_worker_count": int(len(process_workers)),
                "mirrored_worker_count": int(len(mirrored_workers)),
                "device_worker_queue_depth": int(total_device_queue_depth),
                "process_worker_queue_depth": int(total_process_queue_depth),
                "mirrored_worker_queue_depth": int(total_mirrored_queue_depth),
                "inflight": int(self._inflight_count),
                "inflight_max": int(self._inflight_max),
                "inflight_rejected": int(self._inflight_rejected),
            },
        }

    def _invalidate_route_cache(self) -> None:
        self._route_cache.clear()

    @staticmethod
    def _route_payload(route: CommandInterceptorRoute) -> Json:
        return {
            "process_id": route.process_id,
            "device_id": route.device_id,
            "action": route.action,
            "order": route.order,
        }

    @classmethod
    def _route_payloads(cls, routes: list[CommandInterceptorRoute]) -> list[Json]:
        return [cls._route_payload(r) for r in routes]

    @staticmethod
    def _parse_route_payloads(
        routes: Any, *, process_id: str | None = None
    ) -> list[CommandInterceptorRoute]:
        """Parse routes as the manager stores them, keeping its order numbers."""
        if not isinstance(routes, list):
            raise TypeError("routes must be a list")
        out: list[CommandInterceptorRoute] = []
        for route in routes:
            if not isinstance(route, dict):
                raise TypeError("route must be an object")
            route_process_id = str(route.get("process_id") or process_id or "").strip()
            device_id = str(route.get("device_id", "")).strip()
            action = str(route.get("action", "")).strip()
            if not route_process_id or not device_id or not action:
                raise ValueError("route.process_id, device_id and action are required")
            out.append(
                CommandInterceptorRoute(
                    process_id=route_process_id,
                    device_id=device_id,
                    action=action,
                    order=int(route["order"]),
                    allow_when_unavailable=parse_allow_when_unavailable(route),
                )
            )
        return out

    def _apply_interceptor_routes(
        self, process_id: str, routes: Any, *, replace: bool
    ) -> bool:
        """Apply routes the manager has stored for ``process_id``.

        The manager holds the authoritative route list (so a restarted router
        can load it). Both the manager's reply to a registration and its
        ``routes_updated`` event land here, so applying the same routes twice
        must change nothing.
        """
        entries = self._parse_route_payloads(routes, process_id=process_id)
        with self._route_lock:
            before = list(self._routes)
            kept = (
                [r for r in self._routes if r.process_id != process_id]
                if replace
                else list(self._routes)
            )
            present = {(r.process_id, r.device_id, r.action, r.order) for r in kept}
            for entry in entries:
                key = (entry.process_id, entry.device_id, entry.action, entry.order)
                if key not in present:
                    kept.append(entry)
                    present.add(key)
            kept.sort(key=lambda r: r.order)
            self._routes = kept
            self._route_order = max([self._route_order, *(r.order for r in kept)])
            changed = kept != before
            if changed:
                self._invalidate_route_cache()
        return changed

    def _replace_interceptor_routes(self, routes: Any) -> None:
        """Replace every route with the manager's list (router start)."""
        entries = sorted(self._parse_route_payloads(routes), key=lambda r: r.order)
        with self._route_lock:
            self._routes = entries
            self._route_order = max([self._route_order, *(r.order for r in entries)])
            self._invalidate_route_cache()

    def _forward_interceptor_request(self, req: Json, *, error_code: str) -> Json:
        """Send a route registration change to the manager, which stores it."""
        manager = self._manager
        if manager is None:
            return {
                "ok": False,
                "error": {"code": error_code, "message": "manager client not ready"},
            }
        try:
            resp = manager.call(req, timeout_ms=self._device_rpc_timeout_ms)
        except Exception as e:
            resp = {"ok": False, "error": {"code": error_code, "message": str(e)}}
        if not isinstance(resp, dict):
            return {
                "ok": False,
                "error": {"code": error_code, "message": "manager did not answer"},
            }
        # The manager's reply carries the request_id of the router's own call;
        # drop it so the caller's request_id is echoed (its client discards a
        # reply with another id as stale).
        resp = dict(resp)
        resp.pop("request_id", None)
        return resp

    def _drop_interceptor_routes_for_process(self, process_id: str) -> bool:
        """Drop all cached interceptor routes whose process_id matches.

        Distinct from the inherited
        ``ManagedProcessBase._unregister_command_interceptor_routes(self)``
        no-arg hook (called by an interceptor process to deregister
        itself with the manager). This method is the device-router's
        process_id-keyed bulk-removal entry point invoked when a
        downstream interceptor process exits or sends an explicit
        drop. Renamed in PR #55 to remove the LSP signature collision
        that mypy flagged.
        """
        with self._route_lock:
            before = len(self._routes)
            self._routes = [r for r in self._routes if r.process_id != process_id]
            removed = len(self._routes) != before
            if removed:
                self._invalidate_route_cache()
        return removed

    @staticmethod
    def _match_route(
        route: CommandInterceptorRoute, device_id: str, action: str
    ) -> bool:
        if route.device_id != "*" and route.device_id != device_id:
            return False
        if route.action != "*" and route.action != action:
            return False
        return True

    def _command_interceptor_chain(
        self, device_id: str, action: str
    ) -> list[CommandInterceptorRoute]:
        key = (device_id, action)
        cached = self._route_cache.get(key)
        if cached is not None:
            # Touch entry so eviction behaves as LRU.
            self._route_cache.pop(key, None)
            self._route_cache[key] = cached
            return list(cached)
        matches = [r for r in self._routes if self._match_route(r, device_id, action)]
        matches.sort(key=lambda r: r.order)
        ordered: list[CommandInterceptorRoute] = []
        seen: set[str] = set()
        for r in matches:
            if r.process_id in seen:
                continue
            seen.add(r.process_id)
            ordered.append(r)
        self._route_cache[key] = list(ordered)
        max_items = max(32, int(getattr(self, "_route_cache_max", 2048)))
        while len(self._route_cache) > max_items:
            oldest = next(iter(self._route_cache))
            self._route_cache.pop(oldest, None)
        return ordered

    def _handle_command_interceptor(self, req: Json) -> Json:
        rtype = str(req.get("type", ""))
        if rtype == "manager.interceptors.list":
            with self._route_lock:
                routes = self._route_payloads(sorted(self._routes, key=lambda r: r.order))
            return {"ok": True, "result": {"routes": routes}}

        if rtype == "manager.interceptors.register":
            process_id = str(req.get("process_id", ""))
            replace = bool(req.get("replace", False))
            if not process_id:
                return {
                    "ok": False,
                    "error": {"code": "invalid_register", "message": "missing process_id"},
                }
            resp = self._forward_interceptor_request(
                {
                    "type": rtype,
                    "process_id": process_id,
                    "routes": req.get("routes", []),
                    "replace": replace,
                },
                error_code="register_failed",
            )
            if resp.get("ok"):
                result = resp.get("result")
                routes = result.get("routes", []) if isinstance(result, dict) else []
                try:
                    self._apply_interceptor_routes(process_id, routes, replace=replace)
                except Exception as e:
                    return {
                        "ok": False,
                        "error": {"code": "register_failed", "message": str(e)},
                    }
            return resp

        if rtype == "manager.interceptors.unregister":
            process_id = str(req.get("process_id", "")).strip()
            if not process_id:
                return {
                    "ok": False,
                    "error": {"code": "invalid_unregister", "message": "missing process_id"},
                }
            resp = self._forward_interceptor_request(
                {"type": rtype, "process_id": process_id},
                error_code="unregister_failed",
            )
            if resp.get("ok"):
                self._drop_interceptor_routes_for_process(process_id)
            return resp

        return {"ok": False, "error": {"code": "unknown_request"}}

    def _handle_manager_topic(self, topic: str, payload: Json) -> None:
        if topic.startswith("manager.command_interceptor.routes_"):
            self._handle_route_event(topic, payload)
            return
        if topic == "manager.driver_registered":
            self._update_endpoint(payload, "device_id", "rpc_endpoint", self._device_endpoints)
            return
        if topic == "manager.process.rpc_update":
            self._update_endpoint(payload, "process_id", "rpc_endpoint", self._process_endpoints)
            return
        if topic.startswith("manager.driver."):
            self._update_state(payload, "device_id", self._device_states)
            if topic in {"manager.driver.stopped", "manager.driver.failed"}:
                self._device_endpoints.pop(str(payload.get("device_id", "")), None)
            return
        if topic.startswith("manager.process."):
            process_id = self._update_state(payload, "process_id", self._process_states)
            if topic in {"manager.process.exited", "manager.process.failed", "manager.process.removed"}:
                self._process_endpoints.pop(process_id, None)

    def _handle_route_event(self, topic: str, payload: Json) -> None:
        # The manager stores interceptor routes and announces every change,
        # including ones the router did not make (a removed process).
        process_id = str(payload.get("process_id", "")).strip()
        if not process_id:
            return
        try:
            if topic == "manager.command_interceptor.routes_updated":
                self._apply_interceptor_routes(
                    process_id,
                    payload.get("routes", []),
                    replace=bool(payload.get("replace", False)),
                )
            elif topic == "manager.command_interceptor.routes_unregistered":
                self._drop_interceptor_routes_for_process(process_id)
        except (TypeError, ValueError, KeyError):
            return

    def _load_manager_state(self, *, attempts: int = 3) -> None:
        """Load what a restarted router would otherwise not know.

        Driver and process endpoints reach the router as events, and interceptor
        routes as registrations, so a router the manager restarts would start
        with none: device commands would fail and no interceptor would run. Load
        them from the manager before the public port opens; if that fails, the
        router fails to start (and the manager restarts it) rather than route
        commands without their interceptors.
        """
        manager = self._manager
        if manager is None:
            raise RuntimeError("manager client not initialized")
        last: Any = None
        for _ in range(max(1, attempts)):
            try:
                last = manager.call(
                    {"type": "manager.router.state"},
                    timeout_ms=self._device_rpc_timeout_ms,
                )
            except Exception as e:
                last = e
                continue
            if isinstance(last, dict) and last.get("ok"):
                break
        else:
            raise RuntimeError(f"could not load routing state from the manager: {last!r}")
        result = last.get("result") if isinstance(last, dict) else None
        if not isinstance(result, dict):
            raise RuntimeError("manager.router.state returned no result")
        self._apply_manager_state(result)

    def _apply_manager_state(self, state: Json) -> None:
        for item in state.get("devices") or []:
            if isinstance(item, dict):
                self._update_state(item, "device_id", self._device_states)
                self._update_endpoint(item, "device_id", "rpc_endpoint", self._device_endpoints)
        for item in state.get("processes") or []:
            if isinstance(item, dict):
                self._update_state(item, "process_id", self._process_states)
                self._update_endpoint(
                    item, "process_id", "rpc_endpoint", self._process_endpoints
                )
        self._replace_interceptor_routes(state.get("interceptor_routes") or [])

    @staticmethod
    def _update_endpoint(payload: Json, id_key: str, endpoint_key: str, endpoints: dict[str, str]) -> None:
        item_id = str(payload.get(id_key, ""))
        endpoint = payload.get(endpoint_key)
        if item_id and isinstance(endpoint, str):
            endpoints[item_id] = endpoint

    @staticmethod
    def _update_state(payload: Json, id_key: str, states: dict[str, str]) -> str:
        item_id = str(payload.get(id_key, ""))
        state = payload.get("state")
        if item_id and isinstance(state, str):
            states[item_id] = state
        return item_id

    def _handle_manager_pub(self) -> None:
        if self._manager_sub is None:
            return
        while True:
            try:
                topic_b, payload_b = self._manager_sub.recv_multipart(flags=zmq.NOBLOCK)
            except zmq.Again:
                break
            except Exception:
                break
            payload = safe_json_loads(payload_b)
            if isinstance(payload, dict):
                self._handle_manager_topic(topic_b.decode("utf-8", errors="ignore"), payload)

    def _drain_replies(self) -> None:
        while True:
            try:
                item = self._reply_queue.get_nowait()
            except queue.Empty:
                break
            request_id: Any = None
            if isinstance(item, _ReplyItem):
                identity = item.identity
                resp = item.response
                inflight_reserved = bool(item.inflight_reserved)
                request_id = item.request_id
            elif (
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[0], (bytes, bytearray))
                and isinstance(item[1], dict)
            ):
                # Backward compatibility for any queued legacy tuple entries.
                identity = bytes(item[0])
                resp = item[1]
                inflight_reserved = False
            else:
                continue
            if self._external_rpc is None:
                if inflight_reserved:
                    self._release_inflight()
                continue
            try:
                outbound = _inject_request_id(resp, request_id)
                if request_id is not None and isinstance(item, _ReplyItem):
                    outbound = dict(outbound)
                    outbound["request_id"] = request_id
                self._external_rpc.send_multipart([identity, json_dumps(outbound)])
            except Exception:
                pass
            finally:
                if inflight_reserved:
                    self._release_inflight()

    def _send_external_response(
        self, identity: bytes, resp: Json, *, request_id: Any = None
    ) -> None:
        if self._external_rpc is None:
            return
        self._external_rpc.send_multipart(
            [identity, json_dumps(_inject_request_id(resp, request_id))]
        )

    @staticmethod
    def _federation_hop_count(raw: object) -> int:
        if not isinstance(raw, dict):
            return 0
        try:
            return max(0, int(raw.get("hop_count", 0)))
        except Exception:
            return 0

    def _send_mirrored_error(
        self, identity: bytes, *, code: str, message: str, request_id: Any
    ) -> None:
        self._send_external_response(
            identity,
            {"ok": False, "error": {"code": code, "message": message}},
            request_id=request_id,
        )

    def _dispatch_mirrored_command(
        self,
        identity: bytes,
        req: Json,
        *,
        route: MirroredRoute,
        action: str,
    ) -> None:
        req_id = req.get("request_id")
        hop_count = self._federation_hop_count(req.get("federation"))
        if hop_count > 0:
            self._send_mirrored_error(
                identity,
                code="federation_reexport_blocked",
                message="mirrored devices cannot be re-exported to another peer",
                request_id=req_id,
            )
            return
        if not route.allows_device_action(action):
            self._send_mirrored_error(
                identity,
                code="federation_acl_denied",
                message=f"federation policy denied mirrored command {route.local_id!r}.{action}",
                request_id=req_id,
            )
            return
        self._submit_with_inflight(
            identity,
            task_factory=lambda: _MirroredTask(
                identity=identity,
                request=req,
                route=route,
                inflight_reserved=True,
            ),
            worker_factory=lambda: self._ensure_mirrored_worker(route.local_id),
            bucket="mirrored_worker",
            queue_full_message="mirrored worker queue is full",
            request_id=req_id,
        )

    def _dispatch_device_command(self, identity: bytes, req: Json) -> None:
        device_id = str(req.get("device_id", ""))
        action = str(req.get("action", ""))
        params = req.get("params", {})
        req_id = req.get("request_id")
        if not device_id or not action or not isinstance(params, dict):
            resp = {"ok": False, "error": "invalid command"}
            self._send_external_response(identity, resp, request_id=req_id)
            return
        mirrored_route = self._mirrored_routes.get(device_id)
        if mirrored_route is not None:
            self._dispatch_mirrored_command(
                identity, req, route=mirrored_route, action=action
            )
            return

        chain: list[CommandInterceptorRoute]
        with self._route_lock:
            chain = self._command_interceptor_chain(device_id, action)

        interceptor_endpoints: dict[str, str | None] = {}
        interceptor_states: dict[str, str | None] = {}
        for route in chain:
            pid = route.process_id
            interceptor_endpoints[pid] = self._process_endpoints.get(pid)
            interceptor_states[pid] = self._process_states.get(pid)

        source_kind, source_id = self._request_source(req)
        self._submit_with_inflight(
            identity,
            task_factory=lambda: _DeviceTask(
                identity=identity,
                request=req,
                device_id=device_id,
                action=action,
                params=params,
                request_id=req_id,
                caller_process_id=req.get("caller_process_id"),
                source_kind=source_kind,
                source_id=source_id,
                device_endpoint=self._device_endpoints.get(device_id),
                device_state=self._device_states.get(device_id),
                chain=chain,
                interceptor_endpoints=interceptor_endpoints,
                interceptor_states=interceptor_states,
                inflight_reserved=True,
            ),
            worker_factory=lambda: self._ensure_device_worker(device_id),
            bucket="device_worker",
            queue_full_message="device worker queue is full",
            request_id=req_id,
        )

    @staticmethod
    def _nullable_stripped(value: Any) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None

    @classmethod
    def _request_source(cls, req: Json) -> tuple[str | None, str | None]:
        return cls._nullable_stripped(req.get("source_kind")), cls._nullable_stripped(
            req.get("source_id")
        )

    @classmethod
    def _process_request_source(cls, req: Json) -> tuple[str | None, str | None, str | None]:
        caller_process_id = cls._nullable_stripped(req.get("caller_process_id"))
        raw_source_kind = cls._nullable_stripped(req.get("source_kind"))
        source_kind = raw_source_kind.lower() if raw_source_kind is not None else None
        source_id = cls._nullable_stripped(req.get("source_id"))
        if source_kind is None:
            source_kind = "process" if caller_process_id is not None else "manager"
            source_id = source_id or caller_process_id or "rpc"
        elif source_kind == "process" and source_id is None:
            source_id = caller_process_id
        return caller_process_id, source_kind, source_id

    def _process_rpc_endpoint(self, process_id: str) -> str | None:
        endpoint = self._process_endpoints.get(process_id)
        if endpoint is None and process_id == self._process_id and self._rpc_endpoint:
            endpoint = self._rpc_endpoint
            self._process_endpoints[process_id] = endpoint
        return endpoint

    def _dispatch_process_rpc(self, identity: bytes, req: Json) -> None:
        process_id = str(req.get("process_id", ""))
        request = req.get("request")
        request_id = req.get("request_id")
        if not process_id or not isinstance(request, dict):
            resp = {"ok": False, "error": {"code": "invalid_process_rpc"}}
            self._send_external_response(identity, resp, request_id=request_id)
            return
        request_id = request_id if request_id is not None else request.get("request_id")
        params_raw = request.get("params", {})
        caller_process_id, source_kind, source_id = self._process_request_source(req)
        endpoint = self._process_rpc_endpoint(process_id)
        if endpoint is None:
            self._dispatch_manager_rpc(identity, req)
            return
        self._submit_with_inflight(
            identity,
            task_factory=lambda: _ProcessTask(
                identity=identity,
                process_id=process_id,
                request=request,
                endpoint=endpoint,
                action=str(request.get("type", "process.rpc") or "process.rpc"),
                params=params_raw if isinstance(params_raw, dict) else {},
                request_id=request_id,
                caller_process_id=caller_process_id,
                source_kind=source_kind,
                source_id=source_id,
                process_state=self._process_states.get(process_id),
                inflight_reserved=True,
            ),
            worker_factory=lambda: self._ensure_process_worker(process_id),
            bucket="process_worker",
            queue_full_message="process worker queue is full",
            request_id=request_id,
        )

    def _dispatch_manager_rpc(self, identity: bytes, req: Json) -> None:
        req_id = req.get("request_id")
        request = req
        inner_request_id = None
        if isinstance(req.get("request"), dict):
            inner_request_id = req["request"].get("request_id")
        effective_request_id = req_id if req_id is not None else inner_request_id
        if effective_request_id is not None and req.get("request_id") != effective_request_id:
            request = dict(req)
            request["request_id"] = effective_request_id
        self._submit_with_inflight(
            identity,
            task_factory=lambda: _ManagerTask(identity=identity, request=request, inflight_reserved=True),
            worker_factory=self._ensure_manager_worker,
            bucket="manager_worker",
            queue_full_message="manager worker queue is full",
            request_id=req_id,
        )

    def _handle_external_rpc(self) -> None:
        if self._external_rpc is None:
            return
        try:
            identity, payload_b = self._external_rpc.recv_multipart()
        except Exception:
            return
        req = safe_json_loads(payload_b)
        if not isinstance(req, dict):
            resp = {"ok": False, "error": "invalid request"}
            self._send_external_response(identity, resp)
            return

        req_id = req.get("request_id")
        rtype = req.get("type")
        if rtype == "command":
            self._dispatch_device_command(identity, req)
            return
        if rtype == "manager.processes.rpc":
            self._dispatch_process_rpc(identity, req)
            return
        if rtype in {
            "manager.interceptors.register",
            "manager.interceptors.unregister",
            "manager.interceptors.list",
        }:
            resp = self._handle_command_interceptor(req)
            self._send_external_response(identity, resp, request_id=req_id)
            return
        if rtype == "manager.processes.rpc.advertise":
            process_id = str(req.get("process_id", ""))
            rpc_endpoint = req.get("rpc_endpoint")
            if process_id and isinstance(rpc_endpoint, str):
                self._process_endpoints[process_id] = rpc_endpoint
        self._dispatch_manager_rpc(identity, req)

    def _handle_rpc(self, req: Json) -> Json:
        rtype = str(req.get("type", ""))
        common = self._handle_common_rpc(req)
        if common is not None:
            return common
        if rtype == "process.capabilities":
            members = self._with_common_capabilities(
                [method("router.stats", params=None, doc="Return basic router stats.")]
            )
            return {
                "request_id": req.get("request_id"),
                "ok": True,
                "result": capabilities_payload(members),
            }
        if rtype == "router.stats":
            return {
                "request_id": req.get("request_id"),
                "ok": True,
                "result": {
                    "devices": len(self._device_endpoints),
                    "mirrored_devices": len(self._mirrored_routes),
                    "processes": len(self._process_endpoints),
                    "routes": len(self._routes),
                    "queue_depths": self._worker_queue_depth_snapshot(),
                },
            }
        return {"request_id": req.get("request_id"), "ok": False, "error": {"code": "unknown_request"}}

    def run(self) -> None:
        self._init_rpc_router()
        if self._process_id and self._rpc_endpoint:
            self._process_endpoints[self._process_id] = self._rpc_endpoint
        self._manager = self._init_manager_client(
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._device_rpc_timeout_ms,
            process_id=self._process_id,
            subscribe_telemetry=False,
        )
        self._advertise_process_rpc()

        # Subscribe before loading the manager's state so changes made after
        # the snapshot still arrive; applying one twice changes nothing.
        sub = self._ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        sub.setsockopt(zmq.SUBSCRIBE, b"manager.driver_")
        sub.setsockopt(zmq.SUBSCRIBE, b"manager.process.")
        sub.setsockopt(zmq.SUBSCRIBE, b"manager.command_interceptor.routes_")
        sub.connect(self._manager_pub)
        self._manager_sub = sub
        self._load_manager_state()

        self._external_rpc = self._ctx.socket(zmq.ROUTER)
        self._external_rpc.setsockopt(zmq.LINGER, 0)
        try:
            self._external_rpc.bind(self._external_rpc_bind)
        except Exception as e:
            self._external_rpc.close(0)
            raise RuntimeError(f"Router bind failed for {self._external_rpc_bind}: {e}") from e

        # Doorbell PULL end (F2): bound before any worker is created (workers
        # are spawned lazily inside the loop below), so their PUSH connects
        # never race the bind. inproc requires bind-before-connect.
        doorbell = self._ctx.socket(zmq.PULL)
        doorbell.setsockopt(zmq.LINGER, 0)
        doorbell.bind(self._reply_doorbell_endpoint)
        self._reply_doorbell = doorbell

        self._start_heartbeat_thread(state_provider=lambda: "RUNNING")

        poller = zmq.Poller()
        poller.register(self._external_rpc, zmq.POLLIN)
        poller.register(self._manager_sub, zmq.POLLIN)
        poller.register(self._reply_doorbell, zmq.POLLIN)
        if self._rpc_router is not None:
            poller.register(self._rpc_router, zmq.POLLIN)

        try:
            while not self._stop_evt.is_set():
                handlers: dict[zmq.Socket, Callable[[], None]] = {}
                if self._external_rpc is not None:
                    handlers[self._external_rpc] = self._handle_external_rpc
                if self._manager_sub is not None:
                    handlers[self._manager_sub] = self._handle_manager_pub
                if self._reply_doorbell is not None:
                    handlers[self._reply_doorbell] = self._drain_doorbell
                if self._rpc_router is not None:
                    handlers[self._rpc_router] = self._drain_rpc
                poll_and_drain(poller, 50, handlers=handlers)
                self._drain_replies()
        finally:
            self.close()
