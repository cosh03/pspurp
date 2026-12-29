"""Where extracted game data may go: a private directory outside every git work tree."""
import os

from .stream import FormatError


def private_directory(path):
    path = os.path.realpath(path)
    up = path
    while True:
        if os.path.exists(os.path.join(up, ".git")):
            raise FormatError(f"{path} is inside the git tree {up}: game data must not end up in a repository")
        parent = os.path.dirname(up)
        if parent == up:
            break
        up = parent
    os.makedirs(path, exist_ok=True)
    os.chmod(path, 0o700)
    return path
