"""GameMaker 6, 7, 8.0 and 8.1 exe -> data.win. The exe is only read, never run.

    from gm_exe import convert_exe, is_gamemaker_exe
"""
from .convert import Cancelled, Converted, convert_exe, is_gamemaker_exe, read_exe
from .stream import FormatError

__all__ = ["Cancelled", "Converted", "FormatError", "convert_exe", "is_gamemaker_exe", "read_exe"]
