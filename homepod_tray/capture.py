"""Desktop audio capture (WASAPI loopback) exposed as a live, blocking WAV stream.

The stream object behaves like a never-ending WAV file so it can be handed straight
to ``pyatv``'s ``stream_file`` which decodes it with miniaudio and resamples to the
AirPlay receiver's format.
"""

from __future__ import annotations

import array
import io
import logging
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

import pyaudiowpatch as pyaudio

_LOGGER = logging.getLogger(__name__)

OUTPUT_CHANNELS = 2
SAMPLE_WIDTH = 2  # 16-bit PCM

# WAV only has a 32-bit data size, so a "live" stream must claim a finite size.
# At 48 kHz stereo 16-bit this is ~6 hours; the AirPlay worker transparently
# restarts the stream when it is reached.
_MAX_DATA_SIZE = 0xFFFFFFFF - 36


@dataclass(frozen=True)
class LoopbackDevice:
    index: int
    name: str
    sample_rate: int
    channels: int
    is_default: bool

    @property
    def display_name(self) -> str:
        return self.name.replace(" [Loopback]", "")


def list_loopback_devices() -> list[LoopbackDevice]:
    """Return all WASAPI loopback capture devices (one per render endpoint)."""
    pa = pyaudio.PyAudio()
    try:
        try:
            default_index = pa.get_default_wasapi_loopback()["index"]
        except Exception:  # noqa: BLE001 - no default output device
            default_index = None
        devices = []
        for info in pa.get_loopback_device_info_generator():
            devices.append(
                LoopbackDevice(
                    index=int(info["index"]),
                    name=str(info["name"]),
                    sample_rate=int(info["defaultSampleRate"]),
                    channels=int(info["maxInputChannels"]),
                    is_default=info["index"] == default_index,
                )
            )
        return devices
    finally:
        pa.terminate()


def find_device(name: Optional[str]) -> Optional[LoopbackDevice]:
    """Find a loopback device by name, falling back to the system default."""
    devices = list_loopback_devices()
    if name:
        for dev in devices:
            if dev.name == name or dev.display_name == name:
                return dev
        _LOGGER.warning("Audio device '%s' not found, using default", name)
    for dev in devices:
        if dev.is_default:
            return dev
    return devices[0] if devices else None


def _wav_header(sample_rate: int, channels: int, sample_width: int) -> bytes:
    byte_rate = sample_rate * channels * sample_width
    block_align = channels * sample_width
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        _MAX_DATA_SIZE + 36,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        sample_width * 8,
        b"data",
        _MAX_DATA_SIZE,
    )


def downmix_to_stereo(data: bytes, channels: int) -> bytes:
    """Reduce interleaved 16-bit PCM to stereo by taking the front L/R channels."""
    if channels == OUTPUT_CHANNELS:
        return data
    src = array.array("h")
    src.frombytes(data)
    frames = len(src) // channels
    out = array.array("h", bytes(frames * OUTPUT_CHANNELS * SAMPLE_WIDTH))
    if channels == 1:
        out[0::2] = src
        out[1::2] = src
    else:
        out[0::2] = src[0::channels]
        out[1::2] = src[1::channels]
    return out.tobytes()


class LiveWavStream(io.BufferedIOBase):
    """A blocking, read-only WAV stream fed from a capture callback.

    * ``read(n)`` always returns exactly ``n`` bytes until closed (miniaudio treats a
      short read as end-of-stream).
    * If no audio arrives for ``silence_timeout`` seconds, silence is generated so the
      AirPlay session keeps its clock running (WASAPI loopback may stall when nothing
      is playing).
    * The queue is capped at ``max_latency`` seconds; older audio is dropped so
      latency cannot grow unbounded after a stall.
    """

    def __init__(
        self,
        sample_rate: int,
        channels: int = OUTPUT_CHANNELS,
        max_latency: float = 0.5,
        silence_timeout: float = 0.1,
    ) -> None:
        super().__init__()
        self.sample_rate = sample_rate
        self.channels = channels
        self._frame_size = channels * SAMPLE_WIDTH
        self._max_bytes = int(sample_rate * self._frame_size * max_latency)
        self._silence_timeout = silence_timeout
        self._header = bytearray(_wav_header(sample_rate, channels, SAMPLE_WIDTH))
        self._chunks: deque[bytes] = deque()
        self._pending = 0
        self._cond = threading.Condition()
        self._closed = False
        self.bytes_delivered = 0
        self.silence_inserted = 0
        self.dropped = 0

    # -- producer side ----------------------------------------------------

    def feed(self, data: bytes) -> None:
        with self._cond:
            if self._closed:
                return
            self._chunks.append(data)
            self._pending += len(data)
            while self._pending > self._max_bytes and len(self._chunks) > 1:
                old = self._chunks.popleft()
                self._pending -= len(old)
                self.dropped += len(old)
            self._cond.notify()

    # -- io.BufferedIOBase ------------------------------------------------

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            raise io.UnsupportedOperation("unbounded read on live stream")
        out = bytearray()
        if self._header:
            take = min(size, len(self._header))
            out += self._header[:take]
            del self._header[:take]
        while len(out) < size:
            needed = size - len(out)
            with self._cond:
                if self._closed:
                    break
                if not self._chunks:
                    self._cond.wait(self._silence_timeout)
                if self._chunks:
                    chunk = self._chunks[0]
                    if len(chunk) <= needed:
                        self._chunks.popleft()
                        piece = chunk
                    else:
                        piece = chunk[:needed]
                        self._chunks[0] = chunk[needed:]
                    self._pending -= len(piece)
                    out += piece
                    continue
            # Timed out with nothing queued: pad with silence (whole frames only).
            pad = needed - (needed % self._frame_size) or self._frame_size
            pad = min(pad, needed)
            out += bytes(pad)
            self.silence_inserted += pad
        self.bytes_delivered += len(out)
        return bytes(out)

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def readinto(self, buffer) -> int:  # type: ignore[override]
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


class LoopbackCapture:
    """One WASAPI loopback capture fanned out to any number of LiveWavStream sinks.

    The PortAudio stream is opened when the first sink is created and closed when the
    last one is released, so a single capture feeds every connected speaker.
    """

    def __init__(self, device: LoopbackDevice, frames_per_buffer: int = 1024) -> None:
        self.device = device
        self.frames_per_buffer = frames_per_buffer
        self._pa: Optional[pyaudio.PyAudio] = None
        self._pa_stream = None
        self._sinks: list[LiveWavStream] = []
        self._lock = threading.Lock()
        self.last_callback = 0.0

    # -- sinks ----------------------------------------------------------------

    def open_sink(self) -> LiveWavStream:
        sink = LiveWavStream(self.device.sample_rate)
        with self._lock:
            self._sinks.append(sink)
            if self._pa_stream is None:
                self._open()
        return sink

    def close_sink(self, sink: LiveWavStream) -> None:
        sink.close()
        with self._lock:
            if sink in self._sinks:
                self._sinks.remove(sink)
            _LOGGER.info(
                "Sink closed (delivered=%d bytes, silence=%d, dropped=%d)",
                sink.bytes_delivered,
                sink.silence_inserted,
                sink.dropped,
            )
            if not self._sinks:
                self._close()

    @property
    def sink_count(self) -> int:
        return len(self._sinks)

    # -- PortAudio ------------------------------------------------------------

    def _open(self) -> None:
        self._pa = pyaudio.PyAudio()
        channels = self.device.channels

        def callback(in_data, frame_count, time_info, status):  # noqa: ARG001
            self.last_callback = time.monotonic()
            if in_data:
                pcm = downmix_to_stereo(in_data, channels)
                for sink in tuple(self._sinks):
                    sink.feed(pcm)
            return (None, pyaudio.paContinue)

        self._pa_stream = self._pa.open(
            format=pyaudio.paInt16,
            channels=channels,
            rate=self.device.sample_rate,
            input=True,
            input_device_index=self.device.index,
            frames_per_buffer=self.frames_per_buffer,
            stream_callback=callback,
        )
        self._pa_stream.start_stream()
        _LOGGER.info(
            "Capturing '%s' (%d Hz, %d ch -> stereo)",
            self.device.display_name,
            self.device.sample_rate,
            channels,
        )

    def is_active(self) -> bool:
        return bool(self._pa_stream and self._pa_stream.is_active())

    def _close(self) -> None:
        if self._pa_stream is None and self._pa is None:
            return
        if self._pa_stream is not None:
            try:
                self._pa_stream.stop_stream()
                self._pa_stream.close()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error closing capture stream", exc_info=True)
            self._pa_stream = None
        if self._pa is not None:
            self._pa.terminate()
            self._pa = None
        _LOGGER.info("Capture stopped")

    def stop(self) -> None:
        with self._lock:
            for sink in self._sinks:
                sink.close()
            self._sinks.clear()
            self._close()
