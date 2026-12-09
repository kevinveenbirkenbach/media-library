import asyncio

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

from media_library import sources

HEAD_SECONDS = 10
WRITE_SECONDS = sources.SEND_SECONDS


class HeadDeadline(H11Protocol):
    head_timer: asyncio.TimerHandle | None = None
    write_timer: asyncio.TimerHandle | None = None
    close_timer: asyncio.TimerHandle | None = None

    def connection_made(self, transport: asyncio.Transport) -> None:
        super().connection_made(transport)
        drain = transport.close

        def close() -> None:
            drain()
            if transport.get_write_buffer_size() and self.close_timer is None:
                self.close_timer = self.loop.call_later(WRITE_SECONDS, transport.abort)

        transport.close = close
        self._arm()

    def data_received(self, data: bytes) -> None:
        if self.head_timer is None and self.conn.their_state is h11.IDLE:
            self._arm()
        super().data_received(data)
        if self.conn.their_state is not h11.IDLE:
            self._disarm()

    def pause_writing(self) -> None:
        super().pause_writing()
        if self.write_timer is None:
            self.write_timer = self.loop.call_later(WRITE_SECONDS, self.transport.abort)

    def resume_writing(self) -> None:
        super().resume_writing()
        self._stop_writing_timer()

    def on_response_complete(self) -> None:
        super().on_response_complete()
        if self.conn.their_state not in (h11.IDLE, h11.DONE) and not self.transport.is_closing():
            self._close()

    def connection_lost(self, exc: Exception | None) -> None:
        self._disarm()
        self._stop_writing_timer()
        if self.close_timer is not None:
            self.close_timer.cancel()
        super().connection_lost(exc)

    def _arm(self) -> None:
        self.head_timer = self.loop.call_later(HEAD_SECONDS, self._expired)

    def _disarm(self) -> None:
        if self.head_timer is not None:
            self.head_timer.cancel()
            self.head_timer = None

    def _stop_writing_timer(self) -> None:
        if self.write_timer is not None:
            self.write_timer.cancel()
            self.write_timer = None

    def _close(self) -> None:
        if self.transport.get_write_buffer_size():
            self.transport.abort()
        else:
            self.transport.close()

    def _expired(self) -> None:
        self.head_timer = None
        if not self.transport.is_closing():
            self._close()
