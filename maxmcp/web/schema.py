"""Input schema for the browser's supported modeling edits."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator


MAX_EDITS = 128

Dimension = Annotated[float, Field(strict=True, gt=0, le=1e12, allow_inf_nan=False)]
Position = Annotated[float, Field(strict=True, ge=-1e12, le=1e12, allow_inf_nan=False)]
BoxSize = Annotated[
    list[Dimension],
    Field(strict=True, min_length=3, max_length=3, description="Box width, length and height in millimeters"),
]
BottomCenter = Annotated[
    list[Position],
    Field(strict=True, min_length=3, max_length=3, description="World X, Y and Z bottom center in millimeters"),
]
NodeHandle = Annotated[int, Field(strict=True, gt=0, le=0xffffffff)]
OperationID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]


class CreateBox(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["create_box"]
    name: Annotated[str, Field(min_length=1, max_length=128, description="Name of at most 128 UTF-8 bytes")]
    size_mm: BoxSize
    position_mm: BottomCenter

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str) -> str:
        if not name.strip() or "\0" in name or len(name.encode("utf-8")) > 128:
            raise ValueError("Expected a non-empty box name of at most 128 UTF-8 bytes without NUL characters")
        return name


class UpdateBox(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"anyOf": [{"required": ["size_mm"]}, {"required": ["position_mm"]}]},
    )

    op: Literal["update_box"]
    handle: NodeHandle
    size_mm: BoxSize | None = None
    position_mm: BottomCenter | None = None

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        supplied = self.model_fields_set.intersection({"size_mm", "position_mm"})
        if not supplied or any(getattr(self, key) is None for key in supplied):
            raise ValueError("Provide a new box size, position, or both")
        return self


BoxEdit = Annotated[CreateBox | UpdateBox, Field(discriminator="op")]
BoxEdits = Annotated[list[BoxEdit], Field(strict=True, min_length=1, max_length=MAX_EDITS)]
box_edits_adapter = TypeAdapter(BoxEdits)
