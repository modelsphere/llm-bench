"""Render video API request bodies as JSON values, without evaluating expressions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from bench.modules.video_dataset import Mode, VideoSample

_OMIT = object()
_SECRET = re.compile(r"(?:api_?key|api_token|access_token|authorization|password|secret)$", re.I)


def validate_template(template: dict, mode: Mode | Literal["status"]) -> None:
    """Check every branch at edit time, including conditions not exercised by a sample."""
    allowed = {"model", "prompt"}
    required = {"prompt"}
    if mode == "status":
        allowed = required = {"id"}
    elif mode == "flf2v":
        required = {"first_frame", "last_frame"}
        allowed.update(required)
    if mode == "r2v":
        allowed.update(("reference_images", "background_image"))
        required.add("reference_images")

    def visit(node, *, in_list=False, in_each=False):
        if isinstance(node, str) and ("{{" in node or "}}" in node):
            key = node[2:-2]
            if node != "{{" + key + "}}" or not (key in allowed or (in_each and key == "image")):
                raise ValueError("unknown or misplaced video template placeholder")
            return {key}
        if isinstance(node, list):
            return set().union(*(visit(child, in_list=True, in_each=in_each) for child in node))
        if not isinstance(node, dict):
            return set()
        if "$each" in node:
            if (not in_list or in_each or mode != "r2v" or node.keys() != {"$each", "item"}
                    or node["$each"] != "reference_images"):
                raise ValueError("expected $each over reference_images in a list")
            if visit(node["item"], in_each=True) != {"image"}:
                raise ValueError("the repeated item must use {{image}}")
            return {"reference_images"}
        if "$if" in node:
            if in_each or mode == "status":
                raise ValueError("conditions are not allowed here")
            if (not isinstance(node["$if"], str) or node["$if"] not in allowed
                    or len(node) < 2 or node.keys() - {"$if", "then", "else"}):
                raise ValueError("expected $if on an input with then or else")
        for key in node:
            if ("$if" not in node and key.startswith("$")) or "{{" in key or "}}" in key:
                raise ValueError("invalid template key or directive")
            if _SECRET.search(key):
                raise ValueError("keep credentials out of public request templates")
        return set().union(*(visit(value, in_each=in_each) for value in node.values()))

    if "$if" in template:
        raise ValueError("a template must have a JSON object at its root")
    missing = required - visit(template)
    if missing:
        raise ValueError(f"request_template must map {', '.join(sorted(missing))}")


@dataclass
class _Renderer:
    values: dict = field(repr=False)
    used: set[str] = field(default_factory=set)

    def render(self, node, *, image=None):
        if isinstance(node, str) and node.startswith("{{"):
            # Whole-value substitution keeps prompts opaque and arrays typed.
            if node == "{{image}}" and image is not None:
                return image
            key = node[2:-2]
            self.used.add(key)
            return self.values[key] if self.values[key] is not None else _OMIT
        if isinstance(node, list):
            result = []
            for child in node:
                if isinstance(child, dict) and "$each" in child:
                    self.used.add("reference_images")
                    for ref in self.values["reference_images"]:
                        result.append(self.render(child["item"], image=ref))
                else:
                    value = self.render(child, image=image)
                    if value is not _OMIT:
                        result.append(value)
            return result
        if not isinstance(node, dict):
            return node
        if "$if" in node:
            key = node["$if"]
            branch = "then" if self.values[key] else "else"
            return self.render(node[branch], image=image) if branch in node else _OMIT
        result = {}
        for key, child in node.items():
            value = self.render(child, image=image)
            if value is not _OMIT:
                result[key] = value
        return result


def status_body(template: dict, task_id: str | int) -> dict:
    return _Renderer({"id": task_id}).render(template)


def request_body(template: dict, mode: Mode, sample: VideoSample, model: str) -> dict:
    values = {"model": model, "prompt": sample.prompt or None}
    if mode == "flf2v":
        values.update(sample.images)
    elif mode == "r2v":
        values["reference_images"] = [data for role, data in sample.images if role == "reference_image"]
        values["background_image"] = next((data for role, data in sample.images if role == "background_image"), None)
    renderer = _Renderer(values)
    body = renderer.render(template)
    if not isinstance(body, dict) or not body:
        raise ValueError("request_template must produce a JSON object")
    for key, value in values.items():
        if key != "model" and value and key not in renderer.used:
            raise ValueError(f"request_template does not map {key}")
    return body
