"""Multi-instance VICE management — port allocation and instance lifecycle.

Provides ``PortAllocator`` for thread-safe port management,
``ViceInstance`` as a lightweight handle to one running VICE,
and ``ViceInstanceManager`` for acquiring/releasing multiple
concurrent emulator instances.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

from .port_lock import PortLock
from .vice_binary import BinaryViceTransport, ViceJoyportNotAttachedError
from .vice_lifecycle import ViceConfig, ViceProcess, joyport_io_simulation_ports
from ..ethernet import generate_mac, set_cs8900a_mac

logger = logging.getLogger(__name__)


class PortAllocator:
    """Thread-safe, cross-process-safe allocator for TCP monitor ports.

    Allocated ports are held at the OS level via ``bind()`` and a
    file-based ``flock()`` so that concurrent processes cannot claim the
    same port.  The reservation socket is kept open until the caller
    retrieves it with ``take_socket()`` (to close it just before VICE
    starts) or until ``release()`` is called.  The file lock persists
    across the socket-close→VICE-start window, closing the TOCTOU gap.
    """

    def __init__(
        self,
        port_range_start: int = 6511,
        port_range_end: int = 6531,
    ) -> None:
        self._start = port_range_start
        self._end = port_range_end
        self._allocated: set[int] = set()
        self._held_sockets: dict[int, socket.socket] = {}
        self._held_locks: dict[int, PortLock] = {}
        self._lock = threading.Lock()
        PortLock.cleanup_stale()

    def allocate(self, allow_in_use: bool = False) -> int:
        """Return the next free port, reserved at the OS level.

        The port is held via ``bind()`` and a file lock so other
        processes cannot grab it.  If *allow_in_use* is True, ports with
        active listeners are still eligible (used when reusing existing
        VICE instances); no reservation socket is held for those ports.

        Raises ``RuntimeError`` if all ports are exhausted.
        """
        with self._lock:
            for port in range(self._start, self._end):
                if port in self._allocated:
                    continue
                if allow_in_use and self.is_port_in_use(port):
                    self._allocated.add(port)
                    return port
                sock = self._try_bind(port)
                if sock is None:
                    continue
                # Also acquire a file lock for cross-process safety
                port_lock = PortLock(port)
                if not port_lock.acquire():
                    sock.close()
                    continue
                self._allocated.add(port)
                self._held_sockets[port] = sock
                self._held_locks[port] = port_lock
                return port
            raise RuntimeError(
                f"No free ports in range {self._start}-{self._end - 1}"
            )

    def take_socket(self, port: int) -> socket.socket | None:
        """Remove and return the reservation socket for *port*.

        The caller should close it immediately before starting VICE so
        the emulator can bind to the port.  Returns ``None`` if no
        socket is held (e.g. adopted ports).
        """
        with self._lock:
            return self._held_sockets.pop(port, None)

    def take_lock(self, port: int) -> PortLock | None:
        """Remove and return the file lock for *port*.

        The caller becomes responsible for releasing it.  Returns
        ``None`` if no lock is held (e.g. adopted ports).
        """
        with self._lock:
            return self._held_locks.pop(port, None)

    def release(self, port: int) -> None:
        """Mark *port* as available for reuse and close any held socket/lock."""
        with self._lock:
            self._allocated.discard(port)
            sock = self._held_sockets.pop(port, None)
            lock = self._held_locks.pop(port, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if lock is not None:
            lock.release()

    @property
    def allocated_ports(self) -> frozenset[int]:
        """Snapshot of currently allocated ports."""
        with self._lock:
            return frozenset(self._allocated)

    @staticmethod
    def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
        """Return True if *port* has an active TCP listener."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.3)
            s.connect((host, port))
            s.close()
            return True
        except (OSError, ConnectionRefusedError):
            return False

    @staticmethod
    def _try_bind(port: int, host: str = "127.0.0.1") -> socket.socket | None:
        """Try to bind a TCP socket to *port*.

        Returns the bound socket on success, ``None`` if the port is
        already in use.  The socket is set to ``SO_REUSEADDR`` so that
        VICE can rebind immediately after the socket is closed.
        """
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            s.listen(1)
            return s
        except OSError:
            try:
                s.close()
            except OSError:
                pass
            return None


@dataclass
class ViceInstance:
    """Handle to a single running VICE instance."""

    port: int
    process: ViceProcess | None
    transport: BinaryViceTransport
    managed: bool = True
    text_monitor_port: int = 0
    _port_lock: PortLock | None = field(default=None, repr=False)
    _text_port_lock: PortLock | None = field(default=None, repr=False)

    @property
    def pid(self) -> int | None:
        """PID of the underlying VICE process, or ``None`` if adopted."""
        return self.process.pid if self.process else None

    def stop(self) -> None:
        """Close transport, stop the process, and release port locks."""
        try:
            self.transport.close()
        except Exception:
            pass
        try:
            if self.managed and self.process is not None:
                self.process.stop()
        finally:
            if self._text_port_lock is not None:
                self._text_port_lock.release()
                self._text_port_lock = None
            if self._port_lock is not None:
                self._port_lock.release()
                self._port_lock = None


class ViceInstanceManager:
    """Manage multiple concurrent VICE instances.

    Usage::

        with ViceInstanceManager(config) as mgr:
            with mgr.instance() as inst:
                transport = inst.transport
                ...
    """

    def __init__(
        self,
        config: ViceConfig | None = None,
        port_range_start: int = 6511,
        port_range_end: int = 6531,
        reuse_existing: bool = False,
        max_retries: int = 3,
        enable_text_monitor: bool = False,
    ) -> None:
        self._base_config = config or ViceConfig()
        self._allocator = PortAllocator(port_range_start, port_range_end)
        self._reuse_existing = reuse_existing
        self._max_retries = max_retries
        self._enable_text_monitor = enable_text_monitor
        self._instances: list[ViceInstance] = []
        self._lock = threading.Lock()
        self._mac_counter = 0  # monotonic index for unique MAC generation

    def __enter__(self) -> ViceInstanceManager:
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()

    @property
    def active_count(self) -> int:
        """Number of currently active instances."""
        with self._lock:
            return len(self._instances)

    def acquire(self) -> ViceInstance:
        """Allocate a port, start VICE, and return a ready instance.

        If ``reuse_existing`` is True and a listener already exists on the
        allocated port, the manager adopts it (``managed=False``) instead
        of launching a new process.

        Retries with exponential backoff on failure (up to
        ``max_retries`` attempts).

        Raises ``RuntimeError`` if all attempts fail.
        """
        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                port = self._allocator.allocate(
                    allow_in_use=self._reuse_existing,
                )
            except RuntimeError:
                if attempt < self._max_retries:
                    time.sleep(0.1 * attempt)
                    continue
                raise
            try:
                instance = self._start_or_adopt(port)
            except BaseException as exc:
                self._allocator.release(port)
                if not isinstance(exc, Exception):
                    raise  # KeyboardInterrupt/SystemExit: never retry
                if isinstance(exc, ViceJoyportNotAttachedError):
                    raise  # deterministic (extra_args / user config): no retry
                last_error = exc
                if attempt < self._max_retries:
                    logger.warning(
                        "VICE acquire attempt %d/%d on port %d failed: %s",
                        attempt, self._max_retries, port, exc,
                    )
                    time.sleep(0.1 * attempt)
                    continue
                raise
            with self._lock:
                self._instances.append(instance)
            return instance
        # Should not reach here, but just in case
        raise RuntimeError(
            f"Failed to acquire VICE instance after {self._max_retries} "
            f"attempts: {last_error}"
        )

    def release(self, instance: ViceInstance) -> None:
        """Stop an instance and free its port(s)."""
        with self._lock:
            try:
                self._instances.remove(instance)
            except ValueError:
                pass
        instance.stop()
        self._allocator.release(instance.port)
        if instance.text_monitor_port:
            self._allocator.release(instance.text_monitor_port)

    def shutdown(self) -> None:
        """Stop all active instances.

        Every instance is stopped and its ports released even if an
        earlier one raises; the first error is re-raised afterwards.
        """
        with self._lock:
            instances = list(self._instances)
            self._instances.clear()
        first_error: BaseException | None = None
        for inst in instances:
            try:
                inst.stop()
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                if first_error is None:
                    first_error = exc
            finally:
                self._allocator.release(inst.port)
                if inst.text_monitor_port:
                    self._allocator.release(inst.text_monitor_port)
        if first_error is not None:
            raise first_error

    @contextmanager
    def instance(self) -> Iterator[ViceInstance]:
        """Context manager: acquire an instance, auto-release on exit."""
        inst = self.acquire()
        try:
            yield inst
        finally:
            self.release(inst)

    # ------------------------------------------------------------------

    def _start_or_adopt(self, port: int) -> ViceInstance:
        """Start a new VICE or adopt an existing listener on *port*."""
        if self._reuse_existing and PortAllocator.is_port_in_use(port):
            transport = BinaryViceTransport(port=port)
            return ViceInstance(
                port=port, process=None, transport=transport, managed=False,
            )

        # Allocate a text monitor port if requested
        text_monitor_port = 0
        if self._enable_text_monitor:
            text_monitor_port = self._allocator.allocate()

        try:
            return self._start_instance(
                port, text_monitor_port,
            )
        except BaseException:
            # The caller (acquire()) releases the main port; the text
            # monitor port was allocated here, so it must be returned
            # to the allocator here or it leaks on every failed start.
            if text_monitor_port:
                self._allocator.release(text_monitor_port)
            raise

    def _start_instance(
        self, port: int, text_monitor_port: int,
    ) -> ViceInstance:
        """Launch VICE on *port* and connect the binary transport."""
        text_port_lock: PortLock | None = None
        cfg = ViceConfig(
            executable=self._base_config.executable,
            prg_path=self._base_config.prg_path,
            port=port,
            text_monitor_port=text_monitor_port,
            warp=self._base_config.warp,
            ntsc=self._base_config.ntsc,
            sound=self._base_config.sound,
            monitor=self._base_config.monitor,
            console=self._base_config.console,
            minimize=self._base_config.minimize,
            extra_args=list(self._base_config.extra_args),
            joyport_io_simulation=self._base_config.joyport_io_simulation,
            disk_image=self._base_config.disk_image,
            drive_unit=self._base_config.drive_unit,
            sounddev=self._base_config.sounddev,
            soundarg=self._base_config.soundarg,
            soundrate=self._base_config.soundrate,
            soundoutput=self._base_config.soundoutput,
            limit_cycles=self._base_config.limit_cycles,
            env=self._base_config.env,
            ethernet=self._base_config.ethernet,
            ethernet_executable=self._base_config.ethernet_executable,
            ethernet_mode=self._base_config.ethernet_mode,
            ethernet_interface=self._base_config.ethernet_interface,
            ethernet_driver=self._base_config.ethernet_driver,
            ethernet_base=self._base_config.ethernet_base,
            ethernet_mac=self._base_config.ethernet_mac,
        )
        proc = ViceProcess(cfg)

        # Take the file lock BEFORE closing the reservation socket.
        # The file lock bridges the gap between socket close and VICE
        # binding, preventing other processes from stealing the port.
        port_lock = self._allocator.take_lock(port)

        # Release the OS-level port reservation just before VICE starts
        # so the emulator can bind to it.
        reservation = self._allocator.take_socket(port)
        if reservation is not None:
            reservation.close()

        # Same pattern for text monitor port
        if text_monitor_port:
            text_port_lock = self._allocator.take_lock(text_monitor_port)
            text_reservation = self._allocator.take_socket(text_monitor_port)
            if text_reservation is not None:
                text_reservation.close()

        transport = None
        try:
            proc.start()

            # Connect binary transport with retries
            deadline_time = time.monotonic() + 30.0
            last_err = None
            while time.monotonic() < deadline_time:
                if proc._proc is not None and proc._proc.poll() is not None:
                    proc.stop()
                    raise RuntimeError(
                        f"VICE process exited during binary monitor connect on port {port}"
                    )
                try:
                    transport = BinaryViceTransport(
                        port=port,
                        text_monitor_port=text_monitor_port,
                    )
                    break
                except Exception as e:
                    last_err = e
                    time.sleep(1)
            if transport is None:
                proc.stop()
                raise RuntimeError(
                    f"VICE binary monitor on port {port} did not become ready: {last_err}"
                )

            # Verify the listener is actually our VICE process
            listener_pid = ViceProcess.get_listener_pid(port)
            if listener_pid is None and proc.is_sudo_child:
                # lsof frequently cannot inspect root-owned processes,
                # so a sudo-wrapped launch (macOS ethernet) often yields
                # no listener PID.  Don't silently skip: make the gap in
                # verification visible.
                logger.warning(
                    "Cannot resolve listener PID on port %d for the "
                    "sudo-wrapped VICE launch (lsof may be unable to "
                    "inspect root processes); skipping PID verification",
                    port,
                )
            if listener_pid is not None and proc.pid is not None:
                # For a sudo-wrapped launch, proc.pid is the sudo
                # wrapper — the listener is the x64sc child, so accept
                # either the wrapper or the resolved child PID.
                expected_pids = {proc.pid}
                if proc.is_sudo_child:
                    child_pid = proc.resolve_vice_pid()
                    if child_pid is not None:
                        expected_pids.add(child_pid)
                if listener_pid not in expected_pids:
                    proc.stop()
                    raise RuntimeError(
                        f"PID mismatch on port {port}: expected "
                        f"{sorted(expected_pids)}, found {listener_pid}"
                    )

            if port_lock is not None:
                port_lock.update_vice_pid(proc.pid or 0)
            if text_port_lock is not None:
                text_port_lock.update_vice_pid(proc.pid or 0)

            # The I/O-simulation joyport device powers up with every line
            # low (all directions and fire "pressed", measured, #558);
            # release the attached ports so bits 0-4 read idle.  This is
            # not "like a real port": on port 1 VICE still ANDs the
            # device's always-zero bits 5-7 into every $DC01 read, so the
            # guest's keyboard scan sees keys held (see ViceConfig.
            # joyport_io_simulation); port 2 is clean.  Callers launching
            # a ViceProcess themselves must release each attached port:
            # inject_joystick(N, 0).
            jp_ports = joyport_io_simulation_ports(cfg.joyport_io_simulation)
            for jp in jp_ports:
                transport.inject_joystick(jp, 0)
            if jp_ports:
                # Each monitor command halts the 6510; hand the machine
                # back running, as on the option-off path.
                transport.resume()

            # Program unique CS8900a MAC if ethernet is enabled
            if cfg.ethernet:
                mac = cfg.ethernet_mac
                if not mac:
                    with self._lock:
                        mac = generate_mac(self._mac_counter)
                        self._mac_counter += 1
                try:
                    set_cs8900a_mac(transport, mac, base=cfg.ethernet_base)
                    logger.info(
                        "Set CS8900a MAC on port %d: %s",
                        port,
                        ":".join(f"{b:02x}" for b in mac),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to set CS8900a MAC on port %d: %s", port, exc,
                    )

        except BaseException:
            # Any exit short of a returned instance -- an exception from
            # PID verification or the lockfile update, or a
            # KeyboardInterrupt/SystemExit during the 30 s connect loop --
            # must not leave x64sc running: the instance never reaches
            # _instances, so shutdown() could not find it (#514).
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            try:
                proc.stop()
            finally:
                if text_port_lock is not None:
                    text_port_lock.release()
                if port_lock is not None:
                    port_lock.release()
            raise

        return ViceInstance(
            port=port, process=proc, transport=transport, managed=True,
            text_monitor_port=text_monitor_port,
            _port_lock=port_lock, _text_port_lock=text_port_lock,
        )
