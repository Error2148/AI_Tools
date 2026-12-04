from __future__ import annotations

from portable_can.dbc import decode_raw, list_messages, load_database

DBC = """VERSION ""

NS_ :

BS_:

BU_: ECU

BO_ 291 Example: 8 ECU
 SG_ Value : 0|16@1+ (0.1,0) [0|6553.5] "V" ECU
"""


def test_dbc_list_and_decode(tmp_path) -> None:
    path = tmp_path / "network.dbc"
    path.write_text(DBC, encoding="ascii")
    database, loaded_path = load_database(path)
    messages = list_messages(database)
    decoded = decode_raw(database, 0x123, b"\x64\x00\x00\x00\x00\x00\x00\x00")

    assert loaded_path == path
    assert messages[0]["name"] == "Example"
    assert decoded["signals"]["Value"] == 10.0
