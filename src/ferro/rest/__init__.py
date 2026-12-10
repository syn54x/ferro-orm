"""Pieces that let a hand-written web route take a model input as its body.

Each framework has its own module behind its extra: `ferro.rest.fastapi`
behind `ferro-orm[fastapi]`. This package imports no web framework.
"""

from ferro.rest._page import InvalidCursor, Page, decode_page_cursor, encode_page_cursor
from ferro.rest.resource import Resource
