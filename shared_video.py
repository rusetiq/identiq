"""Manage the optional VP9 decoder for a shared camera."""

from concurrent.futures import Future
from importlib.util import find_spec
from multiprocessing import shared_memory
from pathlib import Path
from queue import SimpleQueue
import subprocess
import sys
from threading import Lock, Thread
from weakref import finalize

import numpy as np

from biometrics import FaceError
from vp9_decoder_worker import (
    FRAME_CAPACITY, FRAME_HEADER, MAX_PACKET_SIZE, PACKET_HEADER, dimensions_ok,
)

WORKER_PATH = Path(__file__).with_name("vp9_decoder_worker.py")


class RejectedPacket(ValueError):
    """The live decoder rejected a packet and reset its codec state."""


def serve_io(jobs):
    while command := jobs.get():
        future, operation, args = command
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(operation(*args))
            except BaseException as error:
                future.set_exception(error)
        del command, future, operation, args


def close_resources(process, target, jobs, thread):
    jobs.put(None)
    try:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=1)
        if thread.ident is not None:
            thread.join(timeout=1)
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass
    finally:
        target.close()
        try:
            target.unlink()
        except FileNotFoundError:
            pass


class _Worker:
    def __init__(self):
        target = shared_memory.SharedMemory(create=True, size=FRAME_CAPACITY)
        try:
            process = subprocess.Popen(
                [sys.executable, str(WORKER_PATH), target.name],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
        except BaseException:
            target.close()
            target.unlink()
            raise
        self.process = process
        self.target = target
        self.jobs = SimpleQueue()
        thread = Thread(target=serve_io, args=(self.jobs,), daemon=True, name="vp9-pipe")
        self.close = finalize(self, close_resources, process, target, self.jobs, thread)
        try:
            thread.start()
            ready = self.call(process.stdout.read, 1, timeout=3)
            if ready != b"V":
                raise ValueError("VP9 worker did not start.")
        except BaseException:
            self.close()
            raise

    def call(self, operation, *args, timeout):
        future = Future()
        self.jobs.put((future, operation, args))
        return future.result(timeout=timeout)

    @staticmethod
    def _decode(process, target, packet, keyframe):
        process.stdin.write(PACKET_HEADER.pack(len(packet), keyframe))
        process.stdin.write(packet)
        process.stdin.flush()
        header = process.stdout.read(FRAME_HEADER.size)
        if len(header) != FRAME_HEADER.size:
            raise EOFError("VP9 worker closed its reply pipe.")
        width, height = FRAME_HEADER.unpack(header)
        if not dimensions_ok(width, height):
            raise RejectedPacket("VP9 worker rejected the video packet.")
        # Retain independent pixels while the next request reuses the segment.
        return np.ndarray((height, width, 3), np.uint8, buffer=target.buf).copy()

    def decode(self, packet, keyframe):
        return self.call(self._decode, self.process, self.target, packet, keyframe, timeout=1)


class SharedVideoDecoder:
    """Accept one stream for one shared-camera lease at a time."""

    def __init__(self):
        self._lock = Lock()
        self._worker = None
        self._owner = None
        self._sequence = 0
        self._received_at = None
        self._needs_keyframe = True
        self.available = find_spec("av") is not None

    def warmup(self):
        """Start the optional worker so the first keyframe can decode immediately."""
        with self._lock:
            if not self.available:
                return False
            try:
                self._ensure_worker()
            except (EOFError, OSError, TimeoutError, ValueError):
                return False
            return True

    def close(self):
        with self._lock:
            self._discard()

    def _discard(self):
        worker, self._worker = self._worker, None
        self._needs_keyframe = True
        if worker is not None:
            worker.close()

    def _ensure_worker(self):
        if self._worker is None:
            self._worker = _Worker()

    def decode(self, packet, owner, sequence, received_at):
        if not self.available:
            raise FaceError("video_unavailable", "The VP9 decoder is unavailable. Use JPEG frames.")
        if type(sequence) is not int or sequence < 1 or not 3 <= len(packet) <= MAX_PACKET_SIZE:
            raise FaceError("invalid_image", "Video packet metadata is invalid.")
        if packet[0] >> 4 != 8:
            raise FaceError("invalid_image", "Expected a VP9 profile 0 frame.")
        key_candidate = packet[0] & 0x0C == 0
        if key_candidate:
            # Profile 0 keyframes have a color-range bit after color space.
            # sRGB is reserved for VP9 profiles 1 and 3.
            if len(packet) < 9 or packet[1:4] != b"I\x83B" or packet[4] >> 5 == 7:
                raise FaceError("invalid_image", "Video keyframe header is invalid.")
            encoded_size = int.from_bytes(packet[4:9], "big") >> 4
            width = ((encoded_size >> 16) & 0xFFFF) + 1
            height = (encoded_size & 0xFFFF) + 1
            if not dimensions_ok(width, height):
                raise FaceError("invalid_image", "Video keyframe dimensions are out of range.")
        with self._lock:
            same_source = owner == self._owner
            if (self._received_at is not None and received_at < self._received_at
                    or same_source and sequence <= self._sequence):
                raise FaceError("invalid_image", "Video packet is out of order.")
            if not key_candidate and (not same_source or self._needs_keyframe or sequence != self._sequence + 1):
                raise FaceError("invalid_image", "Video packet requires a fresh keyframe.")
            try:
                self._ensure_worker()
                frame = self._worker.decode(packet, key_candidate)
            except RejectedPacket:
                self._needs_keyframe = True
                raise FaceError("invalid_image", "Video packet could not be decoded.") from None
            except (EOFError, OSError, TimeoutError, ValueError):
                self._discard()
                raise FaceError("video_unavailable", "The VP9 decoder is unavailable. Use JPEG frames.") from None
            self._owner, self._sequence, self._received_at = owner, sequence, received_at
            self._needs_keyframe = False
            return frame
