from rest_framework.exceptions import ParseError


def validate_no_nul_characters(*values):
    # The database driver rejects a text value containing a NUL character, so such a request cannot be served.
    if any('\x00' in value for value in values):
        raise ParseError()
