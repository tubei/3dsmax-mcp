"""Class categories supported by the native parameters handler."""

from typing import Literal, get_args

# Keep this aligned with kKinds in native/src/core/handlers/param_handlers.cpp.
ClassKind = Literal[
    "geometry", "shape", "helper", "light", "camera", "spacewarp", "modifier", "wsmodifier",
    "material", "texmap", "map", "renderer", "atmospheric", "effect", "controller", "float_controller",
    "position_controller", "rotation_controller", "scale_controller", "point3_controller", "transform_controller",
]
CLASS_KINDS = get_args(ClassKind)
