"""Taking part in the community: sign in to itch.io, then join. One phrasing everywhere, with a button doing the
missing step right there (sign-in works from any page; joining is one server call), instead of pointing to another
page in text."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QWidget

from .widgets import WrapLabel, button, primary_button

SIGN_IN, SIGNING_IN, JOIN = "signin", "busy", "join"


def membership_step(ctx, join: bool = True) -> str:
    """What's missing to take part: SIGN_IN, SIGNING_IN (the browser is open), JOIN, or "" (nothing). ``join=False``
    for things that only need the itch.io sign-in (the roadmap ♥)."""
    if getattr(ctx, "itch_login_job", None) is not None:
        return SIGNING_IN
    if not getattr(ctx, "itch_token", ""):
        return SIGN_IN
    me = getattr(ctx, "community_me", None)
    if join and not (me and me.joined):
        return JOIN
    return ""


def membership_text(ctx, what: str, join: bool = True) -> str:
    """The one line for "to <what> you need to …" (``what``: "chat", "share lists", …); "" when nothing's missing."""
    step = membership_step(ctx, join)
    if step == SIGNING_IN:
        return "Finish the sign-in in your browser…"
    if step == SIGN_IN:
        return f"Sign in to itch.io and join the community to {what}." if join else \
            f"Sign in to itch.io to {what}."
    if step == JOIN:
        return f"Join the community to {what}."
    return ""


def step_label(step: str) -> str:
    return {SIGN_IN: "Sign in to itch.io", JOIN: "Join the community"}.get(step, "")


def do_step(ctx, owner: QWidget, join: bool = True, on_joined: Optional[Callable[[], None]] = None,
            on_fail: Optional[Callable[[str], None]] = None) -> None:
    """Take the missing step here: start the itch.io sign-in, or join the community."""
    step = membership_step(ctx, join)
    if step == SIGN_IN:
        from .discover_page import start_itch_login
        start_itch_login(ctx, owner)
    elif step == JOIN:
        join_community(ctx, owner, on_joined, on_fail)


def join_community(ctx, owner: QWidget, on_done: Optional[Callable[[], None]] = None,
                   on_fail: Optional[Callable[[str], None]] = None) -> None:
    """Join on the server (off the UI thread); ``ctx.community_changed`` tells every page. ``on_fail`` gets a
    plain message (default: an error box). The callbacks run only while ``owner`` is alive; the joining flag
    clears either way."""
    from .community_page import _api, _ensure_me
    from .jobs import alive, run_job
    from .widgets import show_error
    if getattr(ctx, "community_joining", False):
        return
    ctx.community_joining = True
    _changed(ctx)

    def work():
        _ensure_me(ctx)
        me = _api(ctx).join()
        ctx.community_me = me
        return me

    def done(_me) -> None:
        ctx.community_joining = False
        _changed(ctx)
        if on_done is not None and alive(owner):
            on_done()

    def fail(msg: str, _details: str = "") -> None:
        ctx.community_joining = False
        _changed(ctx)
        if alive(owner):
            (on_fail or (lambda m: show_error(owner, m)))(msg)
    run_job(work, with_progress=False, on_done=done, on_fail=fail)


def _changed(ctx) -> None:
    sig = getattr(ctx, "community_changed", None)
    if sig is not None:
        sig.emit()


class MembershipPrompt(QWidget):
    """The line saying what's missing to ``what`` + a button doing it. Hidden once nothing is missing; follows
    sign-in / sign-out / join / leave by itself."""

    def __init__(self, ctx, what: str, join: bool = True, primary: bool = False, known_only: bool = False,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MembershipPrompt")
        self.ctx, self.what, self.join = ctx, what, join
        self.known_only = known_only     # ask to join only once the server said we aren't a member
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.text = WrapLabel("")
        self.text.setObjectName("Muted")
        lay.addWidget(self.text, 1)
        self.action = primary_button("", "user") if primary else button("", "user")
        self.action.clicked.connect(lambda: do_step(self.ctx, self, self.join))
        lay.addWidget(self.action, 0, Qt.AlignmentFlag.AlignVCenter)
        ctx.itch_changed.connect(self.refresh)
        sig = getattr(ctx, "community_changed", None)
        if sig is not None:
            sig.connect(self.refresh)
        self.refresh()

    def step(self) -> str:
        step = membership_step(self.ctx, self.join)
        if step == JOIN and self.known_only and getattr(self.ctx, "community_me", None) is None:
            return ""
        return step

    def refresh(self) -> None:
        step = self.step()
        self.text.setText(membership_text(self.ctx, self.what, self.join) if step else "")
        joining = step == JOIN and getattr(self.ctx, "community_joining", False)
        if joining:
            self.text.setText("Joining…")
        self.action.setText(step_label(step))
        self.action.setVisible(step in (SIGN_IN, JOIN))
        self.action.setEnabled(not joining)
        self.setVisible(bool(step))


def membership_prompt(ctx, what: str, join: bool = True, primary: bool = False, known_only: bool = False,
                      parent: QWidget | None = None) -> MembershipPrompt:
    return MembershipPrompt(ctx, what, join, primary, known_only, parent)
