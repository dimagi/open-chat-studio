import django_tables2 as tables
from django.template import Context
from django.template.loader import get_template
from django.utils.dateparse import parse_datetime
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from apps.generics.components import render_component


class ColumnWithHelp(tables.Column):
    def __init__(self, help_text=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.help_text = help_text

    def header(self):
        if not self.help_text:
            return self.verbose_name
        help_html = render_component("ui.help", slot=mark_safe(self.help_text))
        return format_html("""<span>{header}</span>{help}""", header=self.verbose_name, help=help_html)


class ColumnWithCustomHeader(tables.Column):
    def __init__(self, header_template=None, header_context=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.template_path = header_template
        self.template_context = header_context or {}

    def header(self):
        context = {"verbose_name": self.verbose_name, **self.template_context}
        return get_template(self.template_path).render(context)


class TemplateColumn(tables.TemplateColumn):
    """A TemplateColumn that renders `template_name` without re-running context processors per cell.

    django-tables2 passes `request=` to `Template.render`, which runs every context processor for each cell.
    This reuses the table's already-rendered context instead."""

    def render(self, record, table, value, bound_column, **kwargs):
        if not self.template_name:
            return super().render(record=record, table=table, value=value, bound_column=bound_column, **kwargs)
        context = getattr(table, "context", Context())
        additional_context = {
            "default": bound_column.default,
            "column": bound_column,
            "record": record,
            "value": value,
            "row_counter": kwargs["bound_row"].row_counter,
            **self.extra_context,
        }
        with context.update(additional_context):
            flat = context.flatten()
        flat["request"] = getattr(table, "request", None)
        return get_template(self.template_name).render(flat)


class TemplateColumnWithCustomHeader(ColumnWithCustomHeader, TemplateColumn):
    """A Template column that allows custom templates for the column header."""


class TemplateColumnWithHelp(ColumnWithHelp, TemplateColumn):
    """A TemplateColumn that supports help text in the header."""


class TimeAgoColumn(tables.TemplateColumn):
    """
    A column that renders `datetime` instances using the `naturaltime` filter.
    """

    TEMPLATE = """
    {% load humanize %}
    <time datetime="{{ value.isoformat }}" title="{{ value|date:"SHORT_DATETIME_FORMAT" }}">
        {{ value|naturaltime|default:default}}
    </time>
    """

    def __init__(self, *args, **kwargs):
        super().__init__(template_code=self.TEMPLATE, *args, **kwargs)  # noqa B026


class ISOTimeAgoColumn(TimeAgoColumn):
    """A TimeAgoColumn that parses ISO datetime strings before rendering."""

    def render(self, value, **kwargs):  # ty: ignore[incompatible-method-override]
        if isinstance(value, str):
            value = parse_datetime(value)
        return super().render(value=value, **kwargs)


class ArrayColumn(tables.Column):
    """
    A column that renders `array` fields.
    """

    def render(self, value):
        return ", ".join([str(v) for v in value]) if value else ""
