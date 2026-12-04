from __future__ import annotations


def register_hhs_backend() -> None:
    import can.interfaces

    can.interfaces.BACKENDS.setdefault("hhs", ("portable_can.backends.hhs", "HhsBus"))
