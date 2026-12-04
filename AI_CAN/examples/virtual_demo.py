"""Exchange one CAN frame between two virtual buses without hardware."""

from portable_can.session import open_session


def main() -> None:
    channel = "portable-can-demo"
    with (
        open_session(interface="virtual", channel=channel, fd=False) as receiver,
        open_session(interface="virtual", channel=channel, fd=False, listen_only=False) as sender,
    ):
        sender.send(0x123, "01 02")
        frame = receiver.expect(0x123, prefix="01 ??", timeout=1.0)
        if frame is None or frame.data != b"\x01\x02":
            raise SystemExit("Expected the virtual CAN frame 0x123 with data 01 02")
        print(f"Received 0x{frame.arbitration_id:03X}: {frame.data.hex(' ').upper()}")


if __name__ == "__main__":
    main()
