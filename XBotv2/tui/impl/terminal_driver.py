"""Use the Linux event loop for the terminal's file descriptors."""

from __future__ import annotations

import os
import select
import signal
import termios
import tty
from codecs import getincrementaldecoder
from contextlib import suppress
from time import monotonic

from textual import constants, events
from textual._xterm_parser import XTermParser
from textual.drivers.linux_driver import LinuxDriver
from textual.geometry import Size


class LinuxTerminalDriver(LinuxDriver):
    # Keep the terminal's ordered screen updates if the reader falls behind.
    _OUTPUT_LIMIT = 512 * 1024
    is_inline = False
    _output_fd: int | None = None
    _escape_timer = None
    _reading = False

    def start_application_mode(self) -> None:
        def stop_background(*_):
            os.kill(os.getpid(), signal.SIGSTOP)

        signal.signal(signal.SIGTTOU, stop_background)
        try:
            self.attrs_before = termios.tcgetattr(self.fileno)
            attrs = list(self.attrs_before)
            attrs[tty.CC] = list(attrs[tty.CC])
            attrs[tty.LFLAG] = self._patch_lflag(attrs[tty.LFLAG])
            attrs[tty.IFLAG] = self._patch_iflag(attrs[tty.IFLAG])
            attrs[tty.CC][termios.VMIN] = 1
            attrs[tty.CC][termios.VTIME] = 0
            termios.tcsetattr(self.fileno, termios.TCSANOW, attrs)
        finally:
            signal.signal(signal.SIGTTOU, signal.SIG_DFL)

        # Reopen the TTY so nonblocking writes have no effect on stderr's flags.
        try:
            self._output_fd = os.open(
                os.ttyname(self._file.fileno()), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK,
            )
        except OSError:
            termios.tcsetattr(self.fileno, termios.TCSANOW, self.attrs_before)
            raise
        self._output = bytearray()
        self._parser = XTermParser(self._debug)
        self._decode = getincrementaldecoder("utf-8")().decode
        self._saved_winch = signal.signal(signal.SIGWINCH, self._on_resize)
        if not self.is_inline:
            self.write("\x1b[?1049h")
        self.write("\x1b[?25l\x1b[?1004h")
        if not constants.DISABLE_KITTY_KEY:
            # Textual's parser handles key disambiguation but expects plain
            # integer fields for the key and modifiers.
            self.write("\x1b[>1u")
        self._enable_mouse_support()
        self._enable_bracketed_paste()
        if self.is_inline:
            self.write("\n" * self._app.INLINE_PADDING)
        else:
            self._disable_line_wrap()
        self._request_terminal_sync_mode_support()
        self._query_in_band_window_resize()
        self.flush()
        self._reading = True
        self._loop.add_reader(self.fileno, self._read_input)
        self._publish_size()
        if self._must_signal_resume:
            self._must_signal_resume = False
            self.send_message(self.SignalResume())

    def send_message(self, message) -> None:
        self._app.post_message(message)

    def _on_resize(self, *_):
        if not self._in_band_window_resize:
            self._loop.call_soon_threadsafe(self._publish_size)

    def _publish_size(self) -> None:
        if self._output_fd is not None:
            size = Size(*self._get_terminal_size())
            self.send_message(events.Resize(size, size))

    def _read_input(self) -> None:
        data = os.read(self.fileno, 4096)
        if not data:
            self._loop.remove_reader(self.fileno)
            return
        if text := self._decode(data):
            for message in self._parser.feed(text):
                self.process_message(message)
        self._tick_parser()

    def _tick_parser(self) -> None:
        if self._escape_timer is not None:
            self._escape_timer.cancel()
            self._escape_timer = None
        for message in self._parser.tick():
            self.process_message(message)
        # Textual's parser sets this deadline only for an incomplete escape.
        if (deadline := self._parser._timeout_time) is not None:
            self._escape_timer = self._loop.call_later(
                max(0, deadline - monotonic()), self._tick_parser,
            )

    def disable_input(self) -> None:
        if self._reading:
            self._reading = False
            self._loop.remove_reader(self.fileno)
            signal.signal(signal.SIGWINCH, self._saved_winch)
            if self._escape_timer is not None:
                self._escape_timer.cancel()
                self._escape_timer = None
            self._disable_mouse_support()
            with suppress(termios.error):
                termios.tcflush(self.fileno, termios.TCIFLUSH)

    def write(self, data: str) -> None:
        if self._output_fd is None:
            return
        self._output.extend(data.encode(self._file.encoding or "utf-8", errors="replace"))
        while len(self._output) > self._OUTPUT_LIMIT:
            self.flush()
            if len(self._output) > self._OUTPUT_LIMIT:
                select.select([], [self._output_fd], [])

    def flush(self) -> None:
        fd = self._output_fd
        if fd is None or not self._output:
            return
        try:
            sent = os.write(fd, self._output)
        except BlockingIOError:
            sent = 0
        del self._output[:sent]
        if self._output:
            self._loop.add_writer(fd, self.flush)
        else:
            self._loop.remove_writer(fd)

    def stop_application_mode(self) -> None:
        if self._output_fd is None:
            return
        if self.is_inline:
            self._disable_bracketed_paste()
            self._disable_in_band_window_resize()
            self.disable_input()
            with suppress(termios.error):
                termios.tcsetattr(self.fileno, termios.TCSANOW, self.attrs_before)
            self.write("\x1b[<u\x1b[J\x1b[?25h\x1b[?1004l")
            self.flush()
        else:
            super().stop_application_mode()

    def close(self) -> None:
        fd = self._output_fd
        if fd is not None:
            try:
                deadline = monotonic() + 1
                while self._output and select.select([], [fd], [], max(0, deadline - monotonic()))[1]:
                    self.flush()
                    if monotonic() >= deadline:
                        break
            finally:
                self._loop.remove_writer(fd)
                os.close(fd)
                self._output_fd = None


class LinuxInlineTerminalDriver(LinuxTerminalDriver):
    is_inline = True

    def process_message(self, message) -> None:
        if isinstance(message, events.CursorPosition):
            self.cursor_origin = (message.x, message.y)
        else:
            super().process_message(message)
