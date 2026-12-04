"""Exercise both directions of a two-port loopback using only virtual CAN."""

from uuid import uuid4

from portable_can.session import CanSession, open_session


def exchange(
    requester: CanSession,
    responder: CanSession,
    request_id: int,
    response_id: int,
    token: int,
) -> str:
    request = bytes((0x10, token))
    expected = bytes((0x50, token, 0xA5))
    requester.send(request_id, request)
    observed = responder.expect(request_id, prefix=request.hex(), timeout=0.5)
    if observed is None or observed.data != request:
        raise RuntimeError(f"Peer did not receive request 0x{request_id:03X}")

    # The first two replies match only the payload or only the ID, respectively.
    responder.send(response_id + 1, expected)
    responder.send(response_id, bytes((0x50, token ^ 0xFF, 0xA5)))
    responder.send(response_id, expected)

    response = requester.expect(response_id, prefix=f"50 {token:02X} ??", timeout=0.5)
    if response is None or response.data != expected:
        raise RuntimeError(f"No matching response 0x{response_id:03X}")
    return f"0x{response.arbitration_id:03X}: {response.data.hex(' ').upper()}"


def main() -> None:
    # The two sessions are endpoints on one virtual wire, in the same process.
    channel = f"portable-can-request-{uuid4().hex}"
    with (
        open_session(interface="virtual", channel=channel, fd=False, listen_only=False) as can0,
        open_session(interface="virtual", channel=channel, fd=False, listen_only=False) as can1,
    ):
        print("CAN0 -> CAN1 -> CAN0:", exchange(can0, can1, 0x601, 0x611, 0x01))
        print("CAN1 -> CAN0 -> CAN1:", exchange(can1, can0, 0x602, 0x612, 0x02))


if __name__ == "__main__":
    main()
