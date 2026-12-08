"""Print an AWS operation's input/output shape from botocore's bundled service model.

Offline: reads the JSON model shipped with botocore, makes no AWS call.

    uv run python scripts/describe_shape.py bedrock-agentcore-control CreateHarness
"""

import sys

import botocore.session
from botocore.model import ListShape, MapShape, Shape, StructureShape


def render(shape: Shape, depth: int, max_depth: int, seen: frozenset[str]) -> list[str]:
    pad = "  " * depth
    if shape.name in seen or depth > max_depth:
        return [f"{pad}... ({shape.name})"]
    seen = seen | {shape.name}
    lines: list[str] = []
    if isinstance(shape, StructureShape):
        required = set(shape.required_members)
        union = " UNION" if shape.metadata.get("union") else ""
        for name, member in shape.members.items():
            flag = " *required" if name in required else ""
            member_enum = getattr(member, "enum", None)
            enum = f" enum={member_enum}" if member_enum else ""
            lines.append(f"{pad}{name}: {member.type_name}<{member.name}>{flag}{enum}{union}")
            if isinstance(member, StructureShape | ListShape | MapShape):
                lines += render(member, depth + 1, max_depth, seen)
    elif isinstance(shape, ListShape):
        lines.append(f"{pad}[item] {shape.member.type_name}<{shape.member.name}>")
        lines += render(shape.member, depth + 1, max_depth, seen)
    elif isinstance(shape, MapShape):
        lines.append(f"{pad}{{key}}: {shape.value.type_name}<{shape.value.name}>")
        lines += render(shape.value, depth + 1, max_depth, seen)
    return lines


def main() -> None:
    service, operation = sys.argv[1], sys.argv[2]
    max_depth = int(sys.argv[3]) if len(sys.argv) > 3 else 4
    op = botocore.session.get_session().get_service_model(service).operation_model(operation)
    for label, shape in (("INPUT", op.input_shape), ("OUTPUT", op.output_shape)):
        print(f"== {operation} {label} ==")
        if shape is not None:
            print("\n".join(render(shape, 0, max_depth, frozenset())))


if __name__ == "__main__":
    main()
