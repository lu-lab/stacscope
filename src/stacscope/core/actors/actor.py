"""Actor base class and lifecycle."""

import asyncio
import itertools
import logging
import re
from collections.abc import Awaitable, Callable, Iterable

from stacscope.core.actors.mailbox import Mailbox, Priority
from stacscope.core.actors.messages import (
    ChildExited,
    Fault,
    Heartbeat,
    HeartbeatReply,
    Subscribe,
    Unsubscribe,
)
from stacscope.core.actors.ref import ActorRef, Envelope, LocalTransport, Transport, current_sender
from stacscope.core.actors.summary import TRACE, summarize
from stacscope.core.actors.supervision import ChildWatch, HeartbeatPolicy
from stacscope.core.ports.clock import Clock, MonotonicClock, Scheduled

type Link = Callable[[Transport], Transport]
"""Wraps the transport a new actor is reached through (composition-root hook)."""

_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_default_ids = itertools.count()

# Diagnostics come from the runtime, not from each actor (core invariant 6):
# what happens to every actor is written down here, once. Each record starts
# with the address it concerns, as well as being stamped with it, so that it
# reads the same in pytest's live log, which shows no stamp.
_log = logging.getLogger(__name__)
_trace = logging.getLogger(TRACE)


def _fault_level(fault: Fault) -> int:
    return logging.ERROR if fault.fatal else logging.WARNING


def _fatal(fault: Fault) -> str:
    return " (fatal)" if fault.fatal else ""


class _WakeUp:
    """Put in the mailbox by ``stop`` so a loop waiting on an empty one notices.

    Without it, an actor told to stop from outside would sit in ``get()`` until
    something else happened to arrive -- and its ``teardown``, which is what
    releases the hardware, would never run.
    """


class Actor:
    """Base actor: ``setup()`` → ``run()`` → ``teardown()``.

    ``teardown`` runs in a ``finally`` covering both ``setup`` and ``run``, so a
    device opened partway through a failed ``setup`` is still released.
    Subclasses normally override ``handle`` and leave ``run`` as the message loop.

    An actor knows its ``parent`` by address, and tells it what nobody asked
    for with ``report``. Every message arrives with its ``sender``, and
    ``reply`` answers it.
    """

    def __init__(self) -> None:
        self._mailbox = Mailbox()
        self._stopping = False
        self._task: asyncio.Task[None] | None = None
        self._sender: ActorRef | None = None
        self._priority: Priority | None = None
        self._deadlines: list[Scheduled] = []
        self._children: list[ChildWatch] = []
        self._child_names: set[str] = set()
        self._subscribers: dict[ActorRef, None] = {}  # ordered set
        self.ref: ActorRef | None = None
        self.parent: ActorRef | None = None
        """Who this actor reports to; ``None`` for a root. Set at spawn, and
        always the actor's own address less its last segment."""
        self.clock: Clock = MonotonicClock()
        self.started = asyncio.Event()
        """Set once ``setup`` has returned and the mailbox is being served."""
        self.stopped = asyncio.Event()
        self.exit_error: Exception | None = None
        """Why the actor ended, or ``None`` for a clean ``stop()``."""

    async def setup(self) -> None:
        pass

    async def run(self) -> None:
        while not self._stopping:
            envelope, priority = await self._mailbox.take()
            await self._dispatch(envelope, priority)

    async def _dispatch(self, envelope: Envelope, priority: Priority) -> None:
        msg = envelope.msg
        # Checked first, so a trace that is off costs one comparison and never
        # turns a message into text.
        if _trace.isEnabledFor(logging.DEBUG) and not isinstance(msg, _WakeUp):
            sender = envelope.sender.address if envelope.sender is not None else "-"
            _trace.debug(
                "%s <- %s %s: %s%s",
                self.ref.address,
                sender,
                priority.name,
                summarize(msg),
                " (nested)" if self._priority is not None else "",
            )
        if isinstance(msg, ChildExited):
            if msg.error is None:
                _log.info("%s: child %s stopped", self.ref.address, msg.child.address)
            else:
                _log.error("%s: child %s lost: %s", self.ref.address, msg.child.address, msg.error)
        match msg:
            case Subscribe(subscriber):
                # Refs are equal by address, so a relaunched actor's ref is
                # equal to its dead predecessor's and a plain assignment
                # would keep the old key -- and publish into the void.
                self._subscribers.pop(subscriber, None)
                self._subscribers[subscriber] = None
            case Unsubscribe(subscriber):
                self._subscribers.pop(subscriber, None)
            case _WakeUp():
                pass  # only here to end the wait in run
            case msg:
                # Saved and put back, not cleared: a message handled during a
                # gated wait runs inside the handler that is waiting.
                outer = self._sender, self._priority
                self._sender, self._priority = envelope.sender, priority
                try:
                    await self.handle(msg)
                finally:
                    self._sender, self._priority = outer

    async def gated[T](self, aw: Awaitable[T]) -> T:
        """Await ``aw`` -- a wait on this actor's own hardware -- handling,
        meanwhile, only messages more urgent than the one being handled. The
        rest stay queued, in order, until the handler returns. Returns what
        ``aw`` returns. An error from a message handled meanwhile abandons the
        wait and propagates, as it would from the handler itself.

        A child's ``ChildExited`` gets in only if none of that child's earlier
        mail is still queued: an exit waits behind the child's own messages,
        so one behind a NORMAL message waits for the gate to open.

        A wait on another actor is never this: it is a state.
        """
        # Re-entrant by design: the urgent message runs inside this handler,
        # so a handler that gates must leave its state consistent at the wait
        # (the source's refill wait leaves only "stop when you can" for a
        # StopDevice to set). Outside a handler there is nothing to gate on.
        waiting = asyncio.ensure_future(aw)
        above = self._priority
        try:
            while True:
                taking = asyncio.ensure_future(self._mailbox.take(above=above))
                try:
                    await asyncio.wait({waiting, taking}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if not taking.done():
                        taking.cancel()
                if taking.done() and not taking.cancelled():
                    await self._dispatch(*taking.result())
                    continue  # whatever was taken is handled before the wait ends
                return waiting.result()
        finally:
            if not waiting.done():
                waiting.cancel()

    def tell_later(self, seconds: float, msg: object, priority: Priority = Priority.NORMAL) -> Scheduled:
        """Tell this actor ``msg`` after ``seconds`` on its clock: a deadline,
        or a check to make later. Cancel what is returned to call it off; the
        actor's exit cancels any still pending."""
        scheduled: Scheduled

        def deliver() -> None:
            self._deadlines.remove(scheduled)
            self.ref.tell(msg, priority, sender=self.ref)

        scheduled = self.clock.call_later(seconds, deliver)
        # A cancelled one never delivers, so it is let go here instead: an
        # actor that sets a deadline per answer would otherwise keep them all.
        self._deadlines = [d for d in self._deadlines if not d.cancelled()]
        self._deadlines.append(scheduled)
        return scheduled

    async def handle(self, msg: object) -> None:
        """Act on one message. The default passes a ``Fault`` to the parent
        (a root publishes it) and ignores everything else, so a subclass
        ends its own match with ``case _: await super().handle(msg)``, and
        acts on a ``Fault`` only in a case of its own."""
        # Every actor's use for a Fault is to pass it up (user, 2026-10-02):
        # it climbs until something acts on it, and the root tells the
        # clients. Anything else an actor has no use for is ignored, told or
        # asked (user, 2026-09-30). A Fault from the parent came down, to a
        # child subscribed to it: it is no report from below, and sent back up
        # the parent would publish it again, for ever.
        if isinstance(msg, Fault) and (self.parent is None or self._sender != self.parent):
            self._send_up(msg, Priority.NORMAL)  # passed on: logged where it was raised
        elif _trace.isEnabledFor(logging.DEBUG):
            sender = self._sender.address if self._sender is not None else "-"
            _trace.debug("%s ignored %s from %s", self.ref.address, summarize(msg), sender)

    async def teardown(self) -> None:
        pass

    @property
    def sender(self) -> ActorRef | None:
        """Who sent the message being handled: an actor, an ``ask``'s
        one-shot address, or ``None`` from outside any actor.

        Capture it to answer after ``handle`` returns.
        """
        return self._sender

    def reply(self, msg: object) -> None:
        """Answer the message being handled, by telling its sender. A no-op
        when it has none."""
        if self._sender is not None:
            self._sender.tell(msg)

    def report(self, msg: object, priority: Priority = Priority.NORMAL) -> None:
        """Tell the parent something nobody asked for: a ``Fault``, a phase.
        A root has no parent, and publishes it instead. A ``Fault`` is
        logged as it is reported, and again where a root publishes it."""
        if isinstance(msg, Fault) and self.parent is not None:
            _log.log(_fault_level(msg), "%s fault%s: %s", self.ref.address, _fatal(msg), msg.reason)
        self._send_up(msg, priority)

    def _send_up(self, msg: object, priority: Priority) -> None:
        if self.parent is not None:
            self.parent.tell(msg, priority)
        else:
            self.publish(msg, priority)

    def publish(self, msg: object, priority: Priority = Priority.NORMAL) -> None:
        """Send ``msg`` to every subscriber that ``_audience`` chooses. A
        ``Fault`` is logged, with how many heard it."""
        heard = 0
        for subscriber in self._audience(msg):
            subscriber.tell(msg, priority)
            heard += 1
        if isinstance(msg, Fault):
            # The count is the point: a Fault published to nobody was, before
            # there was a log, a Fault nobody ever saw.
            _log.log(
                _fault_level(msg),
                "%s published a fault from %s%s: %s (heard by %d)",
                self.ref.address,
                msg.source.address,
                _fatal(msg),
                msg.reason,
                heard,
            )

    def _audience(self, msg: object) -> Iterable[ActorRef]:
        """Who hears ``msg`` when it is published: every subscriber. Override
        to choose; ``publish`` itself is not overridden, so that what it
        records holds for every actor."""
        return list(self._subscribers)

    def stop(self) -> None:
        """End the message loop once the current message has been handled.

        Safe to call from outside the actor -- which is how a child process
        shuts its device down when the engine goes away.
        """
        self._stopping = True
        self._mailbox.put(Envelope(_WakeUp()), Priority.URGENT)

    def spawn_child(
        self,
        child: "Actor",
        *,
        heartbeat: HeartbeatPolicy | None = None,
        link: Link | None = None,
        name: str | None = None,
    ) -> ActorRef:
        """Start ``child`` on this actor's clock, addressed ``<own address>/<name>``.

        Its exit — or, with a ``heartbeat``, its silence — arrives here as an
        URGENT ``ChildExited``, but never ahead of anything the child sent
        before it: what the child said last is handled first. Sibling names
        must be unique.
        """
        return spawn(
            child, parent=self, clock=self.clock, heartbeat=heartbeat, link=link, name=name
        )

    def _receive(self, envelope: Envelope, priority: Priority) -> None:
        """Receive side of every transport. Heartbeats are answered here, not
        in ``handle``, so they prove the runtime is alive however long a
        handler runs."""
        if isinstance(envelope.msg, Heartbeat):
            if envelope.sender is not None and not self.stopped.is_set():
                envelope.sender.tell(HeartbeatReply(), sender=self.ref)
            return
        if isinstance(envelope.msg, ChildExited):
            # The exit waits for the child's mail (user, 2026-10-05). An exit
            # is sent URGENT so a lost child is heard ahead of routine
            # traffic, but a child that answers and then stops would have its
            # exit overtake the answer still queued here: the parent would act
            # on "gone" without the child's last word. So an exit goes behind
            # the child's own queued mail, if any; no message's priority
            # changes. Raising that mail to URGENT instead was rejected: it
            # would let NORMAL messages into a gated wait. The cost is that an
            # exit behind NORMAL mail waits for a gate to open.
            #
            # It covers what the child sent before its exit was noticed. A
            # child declared dead by heartbeat may still be running, and what
            # it sends afterwards arrives after the exit, indistinguishable
            # by address from a relaunched successor's mail. Across a process
            # boundary it also relies on the host reporting the exit only once
            # the link has delivered its last frame (ProcessHost._reap).
            child = envelope.msg.child
            self._mailbox.put(envelope, priority, behind=lambda queued: queued.sender == child)
            return
        self._mailbox.put(envelope, priority)

    async def _lifecycle(self) -> None:
        try:
            await self.setup()
            self.started.set()
            _log.info("%s started", self.ref.address)
            await self.run()
        except Exception as exc:
            self.exit_error = exc
        finally:
            try:
                for scheduled in self._deadlines:
                    scheduled.cancel()
                await self._stop_children()
                await self.teardown()
            except Exception as exc:
                if self.exit_error is None:
                    self.exit_error = exc
                else:
                    self.exit_error.add_note(f"teardown also failed: {exc!r}")
            finally:
                for watch in list(self._children):
                    watch.close()
                self.stopped.set()


    async def _stop_children(self) -> None:
        """A parent's exit stops its children first, last launched first, so
        nothing is left running with nobody supervising it."""
        # Decided by the user (2026-10-02), reversing the rule that children
        # outlive their parent. Each is waited for: a child finishing a message
        # (a recorder told to finish) completes it, never cut short. Closed
        # first, so a child stopped this way is not reported as lost.
        for watch in reversed(list(self._children)):
            watch.close()
            await watch.stop_child()


def describe(error: BaseException | None) -> str | None:
    """How an actor's ``exit_error`` is reported to whoever supervises it:
    its ``repr`` followed by any notes, or ``None`` for a clean stop."""
    # Not plain repr: notes are how a failed teardown rides along on the error
    # that caused the shutdown (see `_lifecycle`), and repr leaves them out.
    # Everything past this point is a string, so a note not copied here is gone.
    if error is None:
        return None
    return "; ".join([repr(error), *getattr(error, "__notes__", ())])


def adopt(
    parent: Actor,
    child: ActorRef,
    *,
    heartbeat: HeartbeatPolicy | None = None,
    clock: Clock | None = None,
    on_release: Callable[[], None] | None = None,
    on_stop: Callable[[], Awaitable[None]] | None = None,
) -> ChildWatch:
    """Supervise a child this actor did not start -- one in another process.

    Supervision needs only an address: exits are reported by whoever notices
    them, and a heartbeat travels like any other message. ``on_release`` runs
    with the name, just before ``ChildExited``, for whatever else the far side
    owns -- a process to be reaped, a connection to be closed. ``on_stop``
    stops the child and returns once it has ended; the parent's exit awaits
    it, as it does every child's stop.
    """
    name = child.address.rsplit("/", 1)[-1]
    _reserve(parent, name)
    return _watch(parent, child, name, heartbeat, clock or parent.clock, on_release, on_stop)


def spawn(
    actor: Actor,
    *,
    parent: "Actor | ActorRef | None" = None,
    clock: Clock | None = None,
    heartbeat: HeartbeatPolicy | None = None,
    link: Link | None = None,
    name: str | None = None,
) -> ActorRef:
    """Start ``actor`` on the running event loop and return its address.

    ``name`` must match ``[A-Za-z0-9_.-]+``; by default it is derived from the
    class name. With a ``parent``, the address is the parent's path plus the
    name and the actor reports to it; a parent ``Actor`` also hears the
    actor's exit, as ``ChildExited``: URGENT, but never ahead of the
    actor's own earlier mail.

    A parent given as an ``ActorRef`` is in another process: the actor hangs
    from its address and reports to it, and whoever holds the link watches
    it from the far side.
    """
    if name is None:
        name = f"{type(actor).__name__}-{next(_default_ids)}"
    elif not _NAME.fullmatch(name):
        raise ValueError(f"actor name {name!r} must match {_NAME.pattern}")
    local_parent = parent if isinstance(parent, Actor) else None
    if local_parent is not None:
        _reserve(local_parent, name)
        parent = local_parent.ref
    address = name if parent is None else f"{parent.address}/{name}"

    transport: Transport = LocalTransport(actor._receive)
    ref = actor.ref = ActorRef(link(transport) if link else transport, address)
    actor.parent = parent
    if clock is not None:
        actor.clock = clock

    async def stop() -> None:
        actor.stop()
        # The task, not ``stopped``: a task cancelled before its first step
        # (everything is, when a loop shuts down) never runs the code that
        # sets ``stopped``, and its parent would wait for ever.
        await asyncio.wait({actor._task})

    watch = None
    if local_parent is not None:
        watch = _watch(local_parent, ref, name, heartbeat, actor.clock, None, stop)

    async def lifecycle() -> None:
        current_sender.set(ref)  # this task is the actor, so its tells are from it
        cancelled = False
        try:
            await actor._lifecycle()
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # Logged here, in the actor's own process and task, so the record
            # carries its address and the whole traceback, which nothing past
            # this point keeps: what the parent hears is a string.
            if cancelled:
                _log.info("%s cancelled", ref.address)
            elif actor.exit_error is not None:
                _log.error(
                    "%s failed: %s", ref.address, describe(actor.exit_error), exc_info=actor.exit_error
                )
            else:
                _log.info("%s stopped", ref.address)
            if watch is not None:
                if cancelled:
                    watch.report("cancelled")
                else:
                    watch.report(describe(actor.exit_error))

    actor._task = asyncio.create_task(lifecycle())
    return ref


def _reserve(parent: Actor, name: str) -> None:
    if name in parent._child_names:
        raise ValueError(f"{parent.ref.address} already has a child named {name!r}")
    parent._child_names.add(name)


def _watch(
    parent: Actor,
    child: ActorRef,
    name: str,
    heartbeat: HeartbeatPolicy | None,
    clock: Clock,
    on_release: Callable[[], None] | None,
    stop: Callable[[], Awaitable[None]] | None,
) -> ChildWatch:
    watch: ChildWatch

    def release() -> None:
        parent._child_names.discard(name)
        parent._children.remove(watch)
        if on_release is not None:
            on_release()

    watch = ChildWatch(parent.ref, child, release, stop)
    parent._children.append(watch)
    if heartbeat is not None:
        watch.start_heartbeat(heartbeat, clock)
    return watch
