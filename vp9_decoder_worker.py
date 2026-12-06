"""Decode full-resolution VP9 in a process that never imports OpenCV."""

import struct
import sys
from multiprocessing import shared_memory

MAX_PIXELS = 2_097_152
MAX_PACKET_SIZE = 2_000_000
FRAME_CAPACITY = 3 * MAX_PIXELS
PACKET_HEADER = struct.Struct("!IB")
FRAME_HEADER = struct.Struct("!HH")


def dimensions_ok(width, height):
    return (min(width, height) >= 80 and max(width, height) <= 1920
            and width * height <= MAX_PIXELS)


def output_frame(codec, payload, buffer):
    import av

    frames = codec.decode(av.Packet(payload))
    if len(frames) != 1:
        raise ValueError("VP9 packet must produce one visible frame.")
    frame, = frames
    if not dimensions_ok(frame.width, frame.height):
        raise ValueError("VP9 frame dimensions are out of range.")
    pixels = frame.to_ndarray(format="bgr24")
    octets = memoryview(pixels).cast("B")
    buffer[:len(octets)] = octets
    return frame.width, frame.height


def main(name):
    import av

    options = {"track": False} if sys.version_info >= (3, 13) else {}
    target = shared_memory.SharedMemory(name=name, **options)
    if sys.version_info < (3, 13) and sys.platform != 'win32':
        # A fresh subprocess has a separate tracker. Only the parent owns
        # deletion so a crashed worker cannot unlink a live parent segment.
        from multiprocessing import resource_tracker
        resource_tracker.unregister(target._name, "shared_memory")
    try:
        input_stream, output = sys.stdin.buffer, sys.stdout.buffer
        output.write(b"V")
        output.flush()
        codec = None
        while header := input_stream.read(PACKET_HEADER.size):
            if len(header) != PACKET_HEADER.size:
                return
            size, keyframe = PACKET_HEADER.unpack(header)
            if not 3 <= size <= MAX_PACKET_SIZE or keyframe not in (0, 1):
                return
            packet = input_stream.read(size)
            if len(packet) != size:
                return
            try:
                if keyframe:
                    codec = av.CodecContext.create("vp9", "r")
                    codec.thread_count = 1
                    codec.options = {"max_pixels": str(MAX_PIXELS)}
                if codec is None:
                    raise ValueError("VP9 keyframe required.")
                dimensions = output_frame(codec, packet, target.buf)
            except (av.error.FFmpegError, ValueError):
                codec = None
                dimensions = (0, 0)
            output.write(FRAME_HEADER.pack(*dimensions))
            output.flush()
    finally:
        target.close()


if __name__ == "__main__":
    main(sys.argv[1])
