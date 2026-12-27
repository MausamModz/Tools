"""Keep initialization of the receiver in DEX. Compile only the remaining body."""
from dataclasses import dataclass
import re

from androguard.core.bytecodes.dvm import determineNext, determineException


@dataclass(frozen=True)
class Constructor:
    helper: str
    target: str
    words: int
    wrapper_offsets: frozenset


def plan(dex, method):
    code = method.get_code()
    instructions = list(method.get_instructions())
    if not instructions or code.ins_size > 255:
        return None
    this = code.registers_size - code.ins_size
    offset = 0
    wrapper_offsets = set()
    for index, first in enumerate(instructions):
        op = first.get_op_value()
        if op in (0x70, 0x76):
            wrapper_offsets.add(offset)
            break
        if 0x59 <= op <= 0x5f and first.B == this:
            # An initializing field write must run exactly once, before super.
            wrapper_offsets.add(offset)
        elif op in (0x12, 0x13, 0x14, 0x15):
            # Recreate local constants in the helper if a later use needs them.
            if (first.A if op == 0x12 else first.AA) >= this:
                return None
        else:
            return None
        offset += first.get_length()
    else:
        return None
    if index and all(ins.get_op_value() in (0, 0x0e) for ins in instructions[index+1:]):
        # There is no work to delegate after the initializer.
        return None
    receiver = first.C if first.get_op_value() == 0x70 else first.CCCC
    if receiver != code.registers_size - code.ins_size:
        return None
    cls = dex.get_class(method.get_class_name())
    ref = first.cm.get_method_ref(first.BBBB)
    if ref.get_name() != "<init>" or ref.get_class_name() not in (
            cls.get_name(), cls.get_superclassname()):
        return None
    # The wrapper includes the initial delegate. All branch targets must
    # stay in the native body and land on valid instruction boundaries.
    body = {}
    offset += first.get_length()
    for ins in instructions[index+1:]:
        body[offset] = ins
        offset += ins.get_length()
    if not body:
        return None
    for offset, ins in body.items():
        op = ins.get_op_value()
        if 0x28 <= op <= 0x2c or 0x32 <= op <= 0x3d:
            targets = determineNext(ins, offset, method)
            if any(t not in body or body[t].get_op_value() > 255 for t in targets):
                return None
    # A protected range and its handlers must remain entirely in the helper.
    for start, end, *handlers in determineException(dex, method):
        if start not in body or end >= offset or not handlers:
            return None
        if any(target not in body for _, target in handlers):
            return None
    names = {m.get_name() for m in cls.get_methods()}
    helper = "dccInit"
    while helper in names:
        helper += "_"
    return Constructor(helper, ref.get_class_name() + "-><init>" + ref.get_real_descriptor(),
                       code.ins_size, frozenset(wrapper_offsets))


def wrapper(lines, owner, proto, info):
    """Retain register declarations, annotations and the exact original delegate."""
    prefix = []
    for line in lines:
        prefix.append(line)
        text = line.strip()
        if re.match(r"invoke-direct(?:/range)?\s+\{", text):
            if text.split("}", 1)[1].lstrip(" ,").split("#")[0].strip() != info.target:
                raise ValueError(f"Constructor delegate mismatch in {owner}{proto}")
            break
    else:
        raise ValueError(f"Missing constructor delegate in {owner}{proto}")
    name = info.helper + proto
    return prefix + [
        f"    invoke-direct/range {{p0 .. p{info.words - 1}}}, {owner}->{name}\n",
        "    return-void\n.end method\n\n",
        f".method private native synthetic {name}\n.end method\n",
    ]
