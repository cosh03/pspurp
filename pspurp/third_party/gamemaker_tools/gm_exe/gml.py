"""GameMaker 6/7 code as GMS 1.4 GML: constants, open comments, drag-and-drop actions."""
import re

from .stream import FormatError

TOKENS = re.compile(r"//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|\"[^\"]*(?:\"|\Z)|'[^']*(?:'|\Z)|(\.\s*)?\b([A-Za-z_]\w*)")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
NORMAL, BEGIN, END, ELSE, EXIT, REPEAT, VARIABLE, CODE = range(8)
MAX_NESTED = 200


def words(code):
    return {m.group(2) for m in TOKENS.finditer(code) if m.group(2)}


class Constants(dict):
    """The game's constants. Put in place of their names they make the code longer: in all by at most LONGEST characters."""
    LONGEST = 64 << 20

    def __init__(self, values):
        super().__init__(values)
        self.left = self.LONGEST

    def __getitem__(self, name):
        value = super().__getitem__(name)
        self.left -= len(value)
        if self.left < 0:
            raise FormatError("the game's constants fill more code than a game can hold")
        return value


def clean(code, constants=None):
    """Control characters out, a comment or string left open at the end closed, constants of the game put in place."""
    def token(m):
        text = m.group(0)
        if m.group(2):
            if constants and not m.group(1) and m.group(2) in constants:
                return "(" + clean(constants[m.group(2)]) + ")"
            return text
        if text.startswith("/*") and (len(text) < 4 or not text.endswith("*/")):
            return text + "*/"
        if text[0] in "\"'" and (len(text) < 2 or text[-1] != text[0]):
            return text + text[0]
        return text
    return TOKENS.sub(token, CONTROL.sub(" ", code))


def quoted(text):
    quote = "'" if '"' in text else '"'
    return quote + text.replace(quote, "") + quote


def argument(kind, text):
    if kind == 1 or kind == 2 and text.strip()[:1] not in ('"', "'"):  # a string; "both": a string unless quoted
        return quoted(text)
    return text.strip() or "0"


class Actions:
    """One event's action list as one piece of GML. `script(code)` stores a piece as a script and gives its name:
    `exit` inside a code action ends that action only, not the event."""

    def __init__(self, actions, constants, object_name, script, script_name):
        self.a, self.at, self.depth = actions, 0, 0
        self.constants, self.object_name, self.script, self.script_name = constants, object_name, script, script_name

    def gml(self):
        out = []
        while self.at < len(self.a):
            if self.a[self.at].kind in (END, ELSE):  # without a beginning: GameMaker skips it
                self.at += 1
                continue
            out.append(self.statement())
        return "\n".join(out)

    def statement(self):
        self.depth += 1
        if self.depth > MAX_NESTED:
            raise FormatError(f"more than {MAX_NESTED} actions inside each other")
        try:
            return self.one()
        finally:
            self.depth -= 1

    def one(self):
        if self.at >= len(self.a):
            return "{}"
        a = self.a[self.at]
        self.at += 1
        if a.kind == BEGIN:
            out = []
            while self.at < len(self.a) and self.a[self.at].kind != END:
                out.append(self.statement())
            self.at += 1
            return "{\n" + "\n".join(out) + "\n}"
        if a.question:
            test = self.call(a, "__gm_answer = ")
            out = f"{test}\nif ({'!' if a.negate else ''}__gm_answer) " + self.block()
            if self.at < len(self.a) and self.a[self.at].kind == ELSE:
                self.at += 1
                out += "\nelse " + self.block()
            return "{\n" + out + "\n}"
        if a.kind == REPEAT:
            return f"repeat ({self.values(a)[0]}) " + self.block()
        if a.kind == EXIT:
            return "exit;"
        if a.kind == ELSE:
            return "{}"
        return self.call(a)

    def block(self):
        text = self.statement()
        return text if text.startswith("{") else "{\n" + text + "\n}"

    def values(self, a):
        return [clean(argument(k, t), self.constants) for k, t in zip(a.arg_kinds, a.args)] or ["0"]

    @staticmethod
    def relative(a, text):
        return "{\naction_set_relative(1);\n" + text + "\naction_set_relative(0);\n}" if a.relative else text

    def call(self, a, result=""):
        if a.kind == CODE or a.type == 2:
            code = a.args[0] if a.kind == CODE and a.args else a.code
            text = "{\n" + clean(code, self.constants) + "\n}"
            if a.kind != CODE and a.args:  # an action of a library made of code: it reads argument0.. and argument_relative
                text = self.relative(a, f"{result}{self.script(text)}({', '.join(self.values(a))});")
            elif (self.at < len(self.a) or a.who != -1 or result) and words(code) & {"exit", "return"}:
                text = self.script(text) + "();"
            if result and not text.startswith("{"):
                text = result + text
        elif a.kind == VARIABLE:
            name, value = a.args[0], self.values(a)[1]
            text = f"{clean(name, self.constants)} {'+=' if a.relative else '='} {value};"
        elif a.type == 1:
            values = self.values(a)
            if a.function == "action_execute_script" and values[0].isdigit():
                text = f"{result}{self.script_name(int(values[0]))}({', '.join(values[1:])});"
            else:
                text = f"{result}{a.function}({', '.join(values if a.args else [])});"
            text = self.relative(a, text)
        else:
            return f"{result}0;" if result else ""
        if a.applies and a.who != -1:
            target = "other" if a.who == -2 else self.object_name(a.who)
            text = f"with ({target}) {{\n{text}\n}}"
        return text
