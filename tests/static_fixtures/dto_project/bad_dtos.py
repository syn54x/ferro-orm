"""Type-checked (never executed): a generated write DTO built wrongly.

test_static_contracts.py asserts `ty` reports a missing-argument for the
required `token` on line 13 and an unknown-argument for `featured` on line
14, and nothing else.
"""

from pydantic import SecretStr

from articles_dtos import ArticleWrite


ArticleWrite(title="On sorting")
ArticleWrite(title="On sorting", token=SecretStr("t"), featured=True)
