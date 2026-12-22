from rest_framework.filters import BaseFilterBackend

from aqua_voting_tracker.utils.drf.validators import validate_no_nul_characters


class MultiGetFilterBackend(BaseFilterBackend):
    filter_fields_param = 'multiget_filter_fields'
    max_page_size = 200

    def get_filter_fields(self, view):
        return getattr(view, self.filter_fields_param, [])

    def filter_queryset(self, request, queryset, view):
        available_filter_fields = self.get_filter_fields(view)
        if not available_filter_fields:
            return queryset

        query_params = request.query_params
        filter_field = next((field for field in available_filter_fields if field in query_params), None)
        if not filter_field:
            return queryset

        # Empty values match nothing, so a request without a non-empty value gets an empty result.
        filter_value = [value for value in query_params.getlist(filter_field) if value][:self.max_page_size]
        validate_no_nul_characters(*filter_value)
        return queryset.filter(**{filter_field + '__in': filter_value})
