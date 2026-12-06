"""Field definitions for evaluator output schemas.

Defines typed field definitions with validation constraints for different data types.
Uses discriminated unions to ensure type-specific constraints are enforced.
"""

from typing import Literal

from pydantic import BaseModel, field_validator, model_validator


class BaseFieldDefinition(BaseModel):
    """Base class for field definitions with common functionality."""

    description: str
    use_in_aggregations: bool = True
    required: bool = True

    @property
    def python_type(self) -> type:
        """Get the corresponding Python type. Must be implemented by subclasses."""
        raise NotImplementedError

    @property
    def pydantic_fields(self) -> dict:
        return self.model_dump(exclude={"type", "use_in_aggregations", "required"}, exclude_none=True)


class StringFieldDefinition(BaseFieldDefinition):
    """String field with validation constraints."""

    type: Literal["string"]
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None

    @property
    def python_type(self) -> type:
        return str


class IntFieldDefinition(BaseFieldDefinition):
    """Integer field with validation constraints."""

    type: Literal["int"]
    ge: int | None = None
    le: int | None = None

    @property
    def python_type(self) -> type:
        return int


class FloatFieldDefinition(BaseFieldDefinition):
    """Float field with validation constraints."""

    type: Literal["float"]
    ge: float | None = None
    le: float | None = None

    @property
    def python_type(self) -> type:
        return float


class ChoiceFieldDefinition(BaseFieldDefinition):
    type: Literal["choice"]
    choices: list[str]

    @property
    def pydantic_fields(self) -> dict:
        fields = super().pydantic_fields
        # `choices` duplicates the enum the Literal already produces, but it has always been part of
        # the schema the LLM is given, so it stays -- routed through the field that accepts extras.
        fields["json_schema_extra"] = {"choices": fields.pop("choices")}
        return fields

    @property
    def python_type(self) -> type:
        """Return Literal type with allowed choice values."""
        if not self.choices:
            raise ValueError("Choice field must have at least one choice")

        # Check for empty or whitespace-only strings
        if any(not c or not c.strip() for c in self.choices):
            raise ValueError("Choice field cannot contain empty or whitespace-only strings")

        return Literal[tuple(self.choices)]


class BinaryFieldDefinition(BaseFieldDefinition):
    """Binary field stored as integer 1/0; labels are display vocabulary only."""

    type: Literal["binary"]
    true_label: str = "True"
    false_label: str = "False"

    @field_validator("true_label", "false_label")
    @classmethod
    def _label_not_blank(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("Binary labels cannot be empty or whitespace-only")
        return value.strip()

    @model_validator(mode="after")
    def _labels_distinct(self):
        if self.true_label.strip() == self.false_label.strip():
            raise ValueError("Binary labels must be distinct")
        return self

    @property
    def python_type(self) -> type:
        return Literal[0, 1]  # ty: ignore[invalid-explicit-return]

    @property
    def pydantic_fields(self) -> dict:
        fields = self.model_dump(
            exclude={"type", "use_in_aggregations", "required", "true_label", "false_label"},
            exclude_none=True,
        )
        fields["description"] = f"{self.description}. 1 = {self.true_label}, 0 = {self.false_label}"
        return fields


FieldDefinition = (
    StringFieldDefinition | IntFieldDefinition | FloatFieldDefinition | ChoiceFieldDefinition | BinaryFieldDefinition
)
