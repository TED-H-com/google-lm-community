"""Collect literal HTTP/model failure codes without executing server modules."""

import ast
import json
import re
import sys
from pathlib import Path


def literals(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value} if re.fullmatch(r"[a-z][a-z0-9_]+", node.value) else set()
    if isinstance(node, ast.IfExp):
        return literals(node.body) | literals(node.orelse)
    return set()


def collect(root: Path) -> set[str]:
    codes: set[str] = set()
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name == "AnswerWarning":
                    continue
                # NotebookUnavailable derives its problem code from the notice state.
                if name == "Unavailable" and len(node.args) > 1:
                    codes.update(f"notebook_{state}" for state in literals(node.args[1]))
                offset = {"APIError": 1, "ModelError": 0}.get(name)
                if offset is not None and len(node.args) > offset:
                    codes |= literals(node.args[offset])
                for keyword in node.keywords:
                    if keyword.arg == "code":
                        codes |= literals(keyword.value)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id == "code" and node.value:
                        codes |= literals(node.value)
                    elif isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                        for key, value in zip(target.elts, node.value.elts):
                            if isinstance(key, ast.Name) and key.id == "code":
                                codes |= literals(value)
            elif isinstance(node, ast.FunctionDef):
                arguments = node.args.posonlyargs + node.args.args
                for arg, default in zip(arguments[-len(node.args.defaults):], node.args.defaults):
                    if arg.arg == "code":
                        codes |= literals(default)
                for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                    if arg.arg == "code" and default:
                        codes |= literals(default)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "code":
                        codes |= literals(value)
            elif isinstance(node, ast.ClassDef) and node.name == "DatabaseInfo":
                for field in node.body:
                    if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name) and field.target.id == "state":
                        for value in ast.walk(field.annotation):
                            if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value != "ready":
                                codes.add(f"database_{value.value}")
    return codes


if __name__ == "__main__":
    print(json.dumps(sorted(collect(Path(sys.argv[1])))))
